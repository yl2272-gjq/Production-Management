"""Work-hours downloads through the PlanningPanel ASGI application."""
from card_test_utils import CardDatabaseCase


HTTP = '''
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
import os
from urllib.parse import unquote

from openpyxl import load_workbook

from backend.main import app


temp_dir = root / 'temp_dir'
temp_dir.mkdir()
config_file = Path(os.environ['CNC_CONFIG'])
config = json.loads(config_file.read_text(encoding='utf-8'))
config['temp_dir'] = str(temp_dir)
config_file.write_text(json.dumps(config), encoding='utf-8')

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
BEIJING = timezone(timedelta(hours=8))


def get(path):
    return request(path)


def download(path, prefix):
    start = datetime.now(BEIJING)
    status, headers, raw = get(path)
    end = datetime.now(BEIJING)
    assert status == 200, (status, raw[:200])
    assert headers['content-type'] == XLSX, headers
    attachment = "attachment; filename*=utf-8''"
    assert headers['content-disposition'].lower().startswith(attachment), headers
    filename = unquote(headers['content-disposition'][len(attachment):])
    assert filename in {
        prefix + instant.strftime('-%Y%m%d-%H%M.xlsx') for instant in (start, end)
    }, filename
    assert raw[:4] == b'PK\\x03\\x04', raw[:20]
    assert not list(temp_dir.iterdir()), list(temp_dir.iterdir())
    return raw
'''

EXPORT = '''
from backend.services import ledger_mirror
from backend.services.hours_import_service import _excel_values, _snapshot, compare_work_hours_import
from backend.services.workhours_service import SHEET_CONFIG, create_work_hour


def check_export(local):
    content = download('/api/workhours/export/xlsx', '工时台账')
    exported = root / 'manual.xlsx'
    exported.write_bytes(content)
    entries, sheets, diagnostics = _excel_values(exported)
    preview = compare_work_hours_import(entries, sheets, diagnostics, local, 'initialize',
        preview_id='', file_path=exported, source_hash='', warnings=[])
    assert not preview['new'] and not preview['conflicts'], preview
    assert not preview['diagnostics'] and not preview['input_conflicts'], preview
    assert len(preview['same']) == len(local), preview

    # Use the same exporter that the mirror calls, entirely on local files.
    mirror_path = root / 'mirror-format.xlsx'
    meta = ledger_mirror.export_ledger_xlsx(local, mirror_path, revision=1)
    with closing(load_workbook(BytesIO(content), read_only=True)) as wb, closing(
            load_workbook(mirror_path, read_only=True)) as reference:
        assert wb.sheetnames == reference.sheetnames == ['CNC工时', '铣床工时', '钻床工时']
        for sheet in wb.sheetnames:
            assert list(wb[sheet].values) == list(reference[sheet].values), sheet

    digest = hashlib.sha256()
    for sheet, cfg in SHEET_CONFIG.items():
        digest.update(sheet.encode('utf-8'))
        fields = list(cfg['columns'].values())
        if cfg['work_type'] != 'CNC':
            fields.extend(('setup_time', 'parts_per_fixture'))
        for entry in entries:
            if entry['sheet'] == sheet:
                values = [entry['row'][field] for field in fields]
                digest.update(json.dumps(values, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    assert digest.hexdigest() == meta['content_sha256'], (digest.hexdigest(), meta)
'''


class WorkhoursExportTests(CardDatabaseCase):
    def test_empty_ledger_has_three_importable_sheets(self):
        self.run_code(HTTP + EXPORT + '''
check_export([])
''')

    def test_three_types_round_trip_and_export_route_coexists_with_row_route(self):
        self.run_code(HTTP + EXPORT + '''
for index, kind in enumerate(('CNC', '铣床', '钻床'), 1):
    create_work_hour(dict(product_no='PROD', part_no='PART-B-' + str(index), part_name='零件',
        work_type=kind, op_no='2', op_content='精加工', prep_time=1.25, process_time=3.5,
        setup_time=2, parts_per_fixture=3))
    row = create_work_hour(dict(part_no='PART-A-' + str(index), part_name='零件',
        work_type=kind, op_no='1', op_content='粗加工', prep_time=2, process_time=1.75,
        setup_time=1, parts_per_fixture=2))
    assert row['product_no'] == '', row
    record = row['id']
status, headers, body = get('/api/workhours/' + str(record))
assert status == 200 and json.loads(body)['id'] == record, (status, body)
with db.get_db() as conn:
    local, digest = _snapshot(conn)
assert len(local) == 6, local
check_export(local)
''')

    def test_unknown_type_returns_exporters_chinese_detail_and_leaves_no_file(self):
        self.run_code(HTTP + '''
from backend.services.ledger_export import LedgerNotExportable

hours(kind='历史类型')
status, headers, body = get('/api/workhours/export/xlsx')
assert status == 400, (status, body)
detail = json.loads(body)['detail']
assert detail == str(LedgerNotExportable([])) and '无法导出' in detail, detail
assert not list(temp_dir.iterdir()), list(temp_dir.iterdir())
''')


RECONCILE = '''
from openpyxl import Workbook
from backend.services import card_import as ci, workhours_service as wh
from backend.services.hours_import_service import _preview_path, _snapshot

SHEETS = ('CNC工时', '铣床工时', '钻床工时')
HEADERS = (
    ('产品号', '零件号', '零件名', '工序号', '工序内容', '准备时间', '工序工时', '装夹工时', '一板几件'),
    ('产品号', '零件号', '零件名称', '工序号', '工序内容', '准备工时', '新准备工时',
     '工序工时', '新工序工时', '一板几件', '装夹工时'),
    ('产品号', '零件号', '零件名', '工序号', '工序内容', '准备工时', '新准备工时',
     '工序工时', '新工序工时', '一板几件', '装夹工时'),
)
SYSTEM_TITLES = ('系统有-CNC', '系统有-铣床', '系统有-钻床')
RECONCILE_TITLES = ('说明', *SYSTEM_TITLES, 'Excel有系统没有', '两边不同', '红字问题')
ERROR_UNKNOWN = '加工类型不是 CNC / 铣床 / 钻床，未放进“系统有”表'
SETUP_INSTRUCTIONS = '铣床、钻床表需要在‘一板几件’后加一列‘装夹工时’（只需加一次）'


def save_excel(path, rows):
    with closing(Workbook()) as wb:
        wb.remove(wb.active)
        for name, headers, entries in zip(SHEETS, HEADERS, rows):
            ws = wb.create_sheet(name)
            ws.append(headers)
            for entry in entries:
                ws.append(entry)
                for cell in ws[ws.max_row]:
                    if isinstance(cell.value, str):
                        cell.data_type = 's'
        wb.save(path)


def upload(path, mode='append'):
    boundary = 'workhours-append-fixture'
    body = (
        ('--' + boundary + '\\r\\nContent-Disposition: form-data; name="file"; filename="'
         + path.name + '"\\r\\nContent-Type: ' + XLSX + '\\r\\n\\r\\n').encode('utf-8')
        + path.read_bytes() + ('\\r\\n--' + boundary + '--\\r\\n').encode('ascii')
    )
    headers = [(b'origin', b'http://127.0.0.1:18062'),
               (b'content-type', ('multipart/form-data; boundary=' + boundary).encode('ascii')),
               (b'content-length', str(len(body)).encode('ascii'))]
    status, _, raw = request('/api/workhours/import?mode=' + mode, 'POST', body, headers)
    assert status == 200, (status, raw[:250])
    return json.loads(raw)


def reconcile_path(preview_id):
    return '/api/workhours/import/' + preview_id + '/reconcile'


def state(preview_id):
    with db.get_db() as cn:
        return (
            _snapshot(cn),
            [tuple(row) for row in cn.execute('SELECT * FROM work_hours_change_batches ORDER BY rowid')],
            [tuple(row) for row in cn.execute('SELECT * FROM work_hours_changes ORDER BY id')],
            _preview_path(preview_id).read_bytes(),
        )


def system_row(part, name, kind, **extra):
    return wh.create_work_hour(dict(dict(part_no=part, part_name=name, op_no='1', op_content='精加工',
        work_type=kind, prep_time=1, process_time=2, setup_time=0, parts_per_fixture=1), **extra))
'''


class WorkhoursReconcileTests(CardDatabaseCase):
    def test_wrong_header_is_reported_without_changing_the_ledger(self):
        self.run_code(HTTP + RECONCILE + '''
path = root / 'wrong-header.xlsx'
with closing(Workbook()) as wb:
    wb.active.title = 'CNC工时'
    wb.active.append(['错误表头'])
    wb.save(path)

with db.get_db() as cn:
    before = _snapshot(cn)
preview = upload(path)
assert any(item['code'] == 'missing_columns' for item in preview['diagnostics']), preview
assert not preview['new'] and not preview['conflicts'], preview
with db.get_db() as cn:
    assert _snapshot(cn) == before
''')

    def test_partial_download_failures_preserve_records_and_remove_temporary_files(self):
        self.run_code(HTTP + RECONCILE + '''
from unittest.mock import patch
from backend.routers import workhours

system_row('DEMO-CNC', '演示件', 'CNC')
path = root / 'empty-ledger.xlsx'
save_excel(path, ([], [], []))
preview_id = upload(path)['preview_id']
before = state(preview_id)

def fail_after_writing(*args):
    args[-1].write_bytes(b'incomplete')
    raise OSError('simulated output failure')

for function, download_path in [
    ('export_ledger_xlsx', '/api/workhours/export/xlsx'),
    ('build_reconcile_xlsx', reconcile_path(preview_id)),
]:
    with patch.object(workhours, function, side_effect=fail_after_writing):
        try:
            get(download_path)
        except OSError as error:
            assert str(error) == 'simulated output failure'
        else:
            raise AssertionError('the failing writer must fail the download')
    assert not list(temp_dir.iterdir())
    assert state(preview_id) == before
''')

    def test_append_reconcile_layout_sources_read_only_and_paste_for_standard_rows(self):
        self.run_code(HTTP + RECONCILE + '''
older = system_row('PLAN-C', '零件', 'CNC', op_content='铣削')
assert wh.delete_work_hour(older['id'])
import_card_tasks(publish([card(drawing='PLAN-C', names=('铣削',))]))
with db.get_db() as cn:
    op_id = cn.execute('SELECT card_op_id FROM card_import_operations').fetchone()[0]
filled = ci.resolve_batch_hours(op_id, dict(prep_time=3, process_time=5, setup_time=2, parts_per_fixture=1),
    'CNC', 'estimate', save_to_ledger=True)
assert filled['saved_to_ledger']

system_row('MANUAL-M', '手工件', '铣床', op_content='=精加工', prep_time=7, process_time=8, setup_time=2.5)
system_row('BOTH', '同件', 'CNC', product_no='P')
drill_file = root / '钻床导入.xlsx'
save_excel(drill_file, ([], [], [('P', 'IMPORT-D', '导入件', '1', '钻孔', 3, 3, 4, 4, 2, 4.5)]))
seed = upload(drill_file)
assert wh.apply_work_hours_import(seed['preview_id'], [])['imported'] == 1

rows = (
    [('P', 'BOTH', '同件', '1', '精加工', 9, 10, 0, 1),
     ('P', 'NEW-C', '新件', '2', '车削', 1, 2, 0, 1),
     ('P', 'BROKEN', '缺工时件', '1', '车削', 1, None, 0, 1),
     ('P', 'CLASH', '甲件', '1', '车削', 1, 2, 0, 1)],
    [('P', 'NEW-M', '新件', '1', '铣削', 1, 1, 2, 2, 1),
     ('P', 'CLASH', '乙件', '2', '铣削', 1, 1, 2, 2, 1)],
    [],
)
excel = root / '文员台账.xlsx'
save_excel(excel, rows)
preview = upload(excel)
assert [len(preview[k]) for k in ('absent', 'new', 'conflicts', 'diagnostics')] == [3, 2, 1, 2]
before = state(preview['preview_id'])
assert before[0][1] == preview['base_digest']
raw = download(reconcile_path(preview['preview_id']), '台账核对')
after = state(preview['preview_id'])
assert before == after, 'ledger, audit log or preview JSON changed'

with closing(load_workbook(BytesIO(raw))) as wb:
    assert tuple(wb.sheetnames) == RECONCILE_TITLES
    info = list(wb['说明'].values)
    assert [r[1] for r in info if r[0] == 'Excel 文件名'] == [excel.name], info
    assert [r[1] for r in info if r[0] == '预览号'] == [preview['preview_id']], info
    assert [r[1] for r in info if r[0] == '系统台账条数'] == [4], info
    assert [(r[0], r[1]) for r in info if r[0] in RECONCILE_TITLES[1:]] == list(zip(RECONCILE_TITLES[1:], (1, 1, 1, 2, 2, 3))), info

    for pos, (title, ref, origin) in enumerate(zip(SYSTEM_TITLES, HEADERS, ('填写工时', '系统新增', '导入'))):
        header, item = list(wb[title].values)
        assert header == ref + (None, '来源'), header
        assert item[len(ref)] is None and item[-1] == origin, item
        if pos:
            assert item[5] == item[6] and item[7] == item[8], item
            assert item[10] == (2.5, 4.5)[pos - 1], item
    assert [r[0] for r in info if r[0] == SETUP_INSTRUCTIONS] == [SETUP_INSTRUCTIONS], info
    assert wb['系统有-CNC']['H2'].value == 2
    formula_text = wb['系统有-铣床']['E2']
    assert formula_text.value == '=精加工' and formula_text.data_type == 's', formula_text

    added = list(wb['Excel有系统没有'].values)
    assert added[0] == ('表', '行号', '零件号', '零件名', '工序号', '工序内容', '准备', '工序', '装夹', '一板几件')
    assert added[1:] == [('CNC工时', 3, 'NEW-C', '新件', '2', '车削', 1, 2, 0, 1),
                         ('铣床工时', 2, 'NEW-M', '新件', '1', '铣削', 1, 2, 0, 1)], added

    different = list(wb['两边不同'].values)
    assert different[0] == ('零件号', '工序号', '加工类型', '项目', '系统值', 'Excel 值', 'Excel 表/行', '以谁为准')
    assert different[1:] == [('BOTH', '1', 'CNC', '准备工时', 1, 9, 'CNC工时 行 2', None),
                             ('BOTH', '1', 'CNC', '工序工时', 2, 10, 'CNC工时 行 2', None)], different

    red = list(wb['红字问题'].values)
    assert red[0] == ('问题', '零件号', '表', '行', '内容')
    assert [item[1:4] for item in red[1:]] == [('BROKEN', 'CNC工时', '4'), ('CLASH', 'CNC工时', '5'), ('CLASH', '铣床工时', '3')], red
    assert red[2][4] == '行 5“甲件”' and red[3][4] == '行 3“乙件”', red

    # Paste complete data rows into the clerk's headers with the one-time addition.
    pasted = root / '整行粘贴.xlsx'
    paste_rows = tuple([*existing, tuple(wb[title].values)[1]]
                       for existing, title in zip(rows, SYSTEM_TITLES))
    save_excel(pasted, paste_rows)
    again = upload(pasted)
    assert {entry['row']['part_no'] for entry in again['same']} == {'PLAN-C', 'MANUAL-M', 'IMPORT-D'}, again['same']
    evidence = os.getenv('CNC_U1_P45_EVIDENCE')
    if evidence:
        Path(evidence).write_text(json.dumps({
            'base_digest_before': before[0][1], 'base_digest_after': after[0][1],
            'preview_sha256_before': hashlib.sha256(before[3]).hexdigest(),
            'preview_sha256_after': hashlib.sha256(after[3]).hexdigest(),
            'audit_rows_before': len(before[2]), 'audit_rows_after': len(after[2]),
            'sheets': dict((s.title, s.max_row - 1) for s in list(wb)[1:]),
            'copied_same_keys': sorted(e['row']['part_no'] for e in again['same']),
            'copied_same_setup_time': {e['row']['part_no']: e['row']['setup_time'] for e in again['same']},
        }, ensure_ascii=False, indent=2) + '\\n', encoding='utf-8')
''')

    def test_unknown_type_is_counted_and_each_row_is_reported_without_an_extra_sheet(self):
        self.run_code(HTTP + RECONCILE + '''
unknown = {
    hours(drawing='UNKNOWN-1', seq='7', name='=旧工序', kind='磨床'): ('UNKNOWN-1', '7', '=旧工序', '磨床'),
    hours(drawing='UNKNOWN-2', seq='8', name='旧工序二', kind='线切割'): ('UNKNOWN-2', '8', '旧工序二', '线切割'),
}
excel = root / '未知类型核对.xlsx'
save_excel(excel, ([], [], []))
preview = upload(excel)
assert {r['id'] for r in preview['absent']} == unknown.keys()
before = state(preview['preview_id'])
raw = download(reconcile_path(preview['preview_id']), '台账核对')
assert before == state(preview['preview_id'])
with closing(load_workbook(BytesIO(raw))) as wb:
    assert tuple(wb.sheetnames) == RECONCILE_TITLES
    assert [wb[n].max_row for n in SYSTEM_TITLES] == [1, 1, 1]
    counts = [row[1] for row in wb['说明'].values if row[0] == '未知加工类型']
    assert counts == [2], counts
    red = list(wb['红字问题'].values)[1:]
    assert len(red) == len(unknown), red
    for record, (part, op, content, kind) in unknown.items():
        assert (ERROR_UNKNOWN, part, None, None, '零件名：零件；工序号：' + op + '；工序内容：' + content
                + '；加工类型：' + kind + '；本地 ID：' + str(record)) in red, red
''')

    def test_input_parameter_conflicts_report_each_source_sheet(self):
        self.run_code(HTTP + RECONCILE + '''
excel = root / '参数冲突.xlsx'
save_excel(excel, ([('P', 'CHOICE', '同件', '3', '精铣', 2, 6, 0, 1),
                    ('P', 'CHOICE', '同件', '3', '精铣', 4, 6, 0, 1)], [], []))
preview = upload(excel)
group, = preview['input_conflicts']
raw = download(reconcile_path(preview['preview_id']), '台账核对')
with closing(load_workbook(BytesIO(raw))) as wb:
    assert list(wb['红字问题'].values)[1:] == [
        (group['message'], 'CHOICE', 'CNC工时', '2,3', '行 2 准备工时：2.0；行 3 准备工时：4.0')
    ]
''')

    def test_red_operation_names_keep_the_operation_number_and_row_ranges(self):
        self.run_code(HTTP + RECONCILE + '''
excel = root / '工序名称冲突.xlsx'
save_excel(excel, ([], [
    ('P', 'OP-CONFLICT', '同件', '三', '精铣厚度', 2, 2, 6, 6, 1),
    ('P', 'OP-CONFLICT', '同件', '三', '精铣厚度', 2, 2, 6, 6, 1),
    ('P', 'OP-CONFLICT', '同件', '三', '精铣厚度', 2, 2, 6, 6, 1),
    ('P', 'OP-CONFLICT', '同件', '三', '厚度精铣', 2, 2, 6, 6, 1),
], []))
preview = upload(excel)
diagnostic, = preview['diagnostics']
assert diagnostic['code'] == 'operation_name_conflict'
raw = download(reconcile_path(preview['preview_id']), '台账核对')
with closing(load_workbook(BytesIO(raw))) as wb:
    assert list(wb['红字问题'].values)[1:] == [
        (diagnostic['message'], 'OP-CONFLICT', '铣床工时', '2—5', '工序 三：行 2—4“精铣厚度”；行 5“厚度精铣”')
    ]
''')

    def test_initialize_missing_and_malformed_preview_ids_return_400(self):
        self.run_code(HTTP + RECONCILE + '''
excel = root / '初始化.xlsx'
save_excel(excel, ([('P', 'INIT', '零件', '1', '铣削', 1, 2, 0, 1)], [], []))
preview = upload(excel, 'initialize')
before = state(preview['preview_id'])
for preview_id, detail in (
    (preview['preview_id'], '核对结果只用于从 Excel 追加的预览'),
    ('0' * 32, '导入预览不存在，请重新预览'),
    ('invalid-123', '导入预览不存在，请重新预览'),
):
    status, _, body = get(reconcile_path(preview_id))
    assert status == 400, (status, body)
    assert json.loads(body)['detail'] == detail, body
assert before == state(preview['preview_id'])
assert not list(temp_dir.iterdir()), list(temp_dir.iterdir())
''')
