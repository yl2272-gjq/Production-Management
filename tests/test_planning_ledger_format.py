"""Value-only backups round-trip, including optional mill/drill columns."""
import card_test_utils

SETUP = '''
from backend.services import workhours_service as wh, ledger_export as le
from openpyxl import load_workbook, Workbook
'''

class LedgerExportTests(card_test_utils.CardDatabaseCase):
    def test_six_rows_roundtrip_and_nondefault_milling_fixture(self):
        self.run_code(SETUP+'''
for kind in ('CNC','铣床','钻床'):
 for i in range(2):
  wh.create_work_hour(dict(product_no='',part_no=kind+str(i),part_name='零件',op_no='五' if i else '1',op_content='加工',prep_time=3,process_time=7.69230769230769,setup_time=3,parts_per_fixture=4 if kind=='铣床' else 8,work_type=kind))
file=root/'export.xlsx'
with db.get_db() as con:result=le.export_ledger_xlsx(con,file)
assert result['rows']==6 and result['sha256']==hashlib.sha256(file.read_bytes()).hexdigest()
p=wh.preview_work_hours_import(file,mode='initialize')
assert len(p['same'])==6 and not p['new'] and not p['conflicts'] and not p['input_conflicts'] and not p['errors'],p
w=load_workbook(file,data_only=False)
assert list(w['铣床工时'].values)[0]==('产品号','零件号','零件名称','工序号','工序内容','新准备工时','新工序工时','装夹工时','一板几件')
assert all(c.data_type!='f' for s in w for row in s for c in row)
w.close()
before=[{f:r[f] for f in wh.FIELDS} for r in wh.list_work_hours()['items']]
wh.apply_work_hours_import(p['preview_id'],[],confirm_initialize=True)
after=[{f:r[f] for f in wh.FIELDS} for r in wh.list_work_hours()['items']]
assert sorted(before,key=lambda r:(r['part_no'],r['op_no']))==sorted(after,key=lambda r:(r['part_no'],r['op_no']))
''')

    def test_optional_columns_absent_blank_valid_invalid(self):
        self.run_code(SETUP+'''
for kind,sheet,name in [('铣床','铣床工时','零件名称'),('钻床','钻床工时','零件名')]:
 for mode in ('append','initialize'):
  for extra,values,want in [(False,[],(0,1)),(True,[None,None],(0,1)),(True,[3,4],(3,4)),(True,[-1,4],None),(True,[0,1.5],None)]:
   w=Workbook();s=w.active;s.title=sheet
   s.append(['产品号','零件号',name,'工序号','工序内容','新准备工时','新工序工时']+(['装夹工时','一板几件'] if extra else []))
   s.append(['产品','P','零件','1','加工',1,2]+values)
   f=root/'input.xlsx';w.save(f);w.close()
   p=wh.preview_work_hours_import(f,mode=mode)
   report=next(r for r in p['sheets'] if r['sheet']==sheet)
   assert report['optional_columns']==(['装夹工时','一板几件'] if extra else []),report
   if want is None:assert any(d['code']=='invalid_hours' for d in p['diagnostics']),p
   else:
    row=p['new'][0]['row'];assert (row['setup_time'],row['parts_per_fixture'])==want,row
    assert row==dict(product_no='产品',part_no='P',part_name='零件',op_no='1',op_content='加工',prep_time=1.0,process_time=2.0,setup_time=float(want[0]),parts_per_fixture=want[1],work_type=kind)
''')

    def test_unknown_type_cannot_silently_disappear(self):
        self.run_code(SETUP+'''
# Historical dirty row: fix 5B rejects unknown types at the manual API, so plant it directly.
with db.get_db() as con:
 con.execute("INSERT INTO work_hours(product_no,part_no,part_name,op_no,op_content,prep_time,process_time,setup_time,parts_per_fixture,work_type) VALUES ('','P','零件','1','加工',0,0,0,1,'其他')")
try:wh.create_work_hour(dict(part_no='Q',part_name='零件',op_no='1',op_content='加工',work_type='其他'))
except ValueError:pass
else:raise AssertionError('manual API accepted unknown work type')
with db.get_db() as con:
 try:le.export_ledger_xlsx(con,root/'export.xlsx')
 except ValueError as exc:assert '未知加工类型' in str(exc)
 else:raise AssertionError('unknown rows lost')
''')
