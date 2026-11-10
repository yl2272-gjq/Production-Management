"""Exact-code ledger with persistent, revision-guarded Excel previews."""
from collections import Counter
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
import hashlib
import json
import os
import uuid

from openpyxl import Workbook, load_workbook
from cleaning import norm_name
from exchange_v1 import normalize_key
from registry import Registry, actor_value, dumps, now
from runtime_config import require_isolated_path

UNITS = ('JJ','HGX','PQ','CG','ZL')
CORE = ['工序代码','工序名称','备注','所属部门']


def department_column(columns):
    return '车间或部门' if '车间或部门' in columns else '所属部门'


def unit_value(unit):
    unit = normalize_key(unit or '')
    if unit and unit not in UNITS: raise ValueError('非法部门：'+unit)
    return unit or None


def row_value(code, name, unit, note, columns=None):
    code = normalize_key(str(code or ''))
    if not code or not isinstance(name, str) or not norm_name(name):
        raise ValueError('完整工序代码和名称不能为空')
    unit = unit_value(unit)
    columns = deepcopy(columns or {})
    columns.update({'工序代码':code,'工序名称':name,department_column(columns):unit or '', '备注':note or ''})
    return dict(procedure_code=code,name=name,unit_code=unit,note=note or '',columns=columns)


class Ledger:
    def __init__(self, registry=None):
        self.store = registry or Registry()

    @property
    def revision(self):
        with self.store.transaction() as con: return Registry.revision(con)

    @staticmethod
    def _get(con, code):
        r = con.execute('SELECT * FROM ledger WHERE code=?',(code,)).fetchone()
        return dict(json.loads(r['row_json']), revision=r['revision']) if r else None

    def get(self, code):
        with self.store.transaction() as con: return self._get(con, normalize_key(code))

    def search(self, query=''):
        with self.store.transaction() as con:
            rows = [dict(json.loads(r['row_json']),revision=r['revision']) for r in con.execute('SELECT * FROM ledger ORDER BY code')]
        query = normalize_key(query)
        return [r for r in rows if not query or query in normalize_key(r['procedure_code']+r['name']+(r['unit_code'] or '')+r['note'])]

    @staticmethod
    def _put(con, row, actor):
        columns=json.loads(con.execute("SELECT value FROM meta WHERE key='columns'").fetchone()[0])
        dept=department_column(columns)
        row['columns'].pop('所属部门' if dept=='车间或部门' else '车间或部门',None)
        row['columns'][dept]=row['unit_code'] or ''
        for h in columns: row['columns'].setdefault(h,'')
        old = Ledger._get(con, row['procedure_code'])
        before = {k:v for k,v in old.items() if k != 'revision'} if old else None
        if before == row: return old
        rev = Registry.revision(con)+1
        con.execute("UPDATE meta SET value=? WHERE key='ledger_revision'",(str(rev),))
        con.execute('INSERT OR REPLACE INTO ledger VALUES (?,?,?)',(row['procedure_code'],dumps(row),rev))
        Registry.record(con,'ledger_change',actor,{'before':old,'after':dict(row,revision=rev)})
        return dict(row,revision=rev)

    def upsert(self, code, name, unit_code, note, actor, expected_ledger_revision):
        actor = actor_value(actor)
        with self.store.transaction() as con:
            Registry.check_revision(con,expected_ledger_revision)
            old = self._get(con,normalize_key(code))
            return self._put(con,row_value(code,name,unit_code,note,old['columns'] if old else None),actor)

    def rename(self, code, new_code, actor, expected_ledger_revision):
        actor = actor_value(actor); code = normalize_key(code); new_code = normalize_key(new_code)
        with self.store.transaction() as con:
            Registry.check_revision(con,expected_ledger_revision)
            old = self._get(con,code)
            if not old: raise ValueError('工序不存在')
            for r in con.execute('SELECT body_json FROM batches'):
                if any(o.get('procedure_code')==code for c in json.loads(r[0])['cards'] for o in c['operations']):
                    raise ValueError('已使用代码禁止直接改名；请新增正确项并显式处理关联')
            if not new_code or self._get(con,new_code): raise ValueError('新代码无效或已存在')
            con.execute('DELETE FROM ledger WHERE code=?',(code,))
            self._put(con,row_value(new_code,old['name'],old['unit_code'],old['note'],old['columns']),actor)
            Registry.record(con,'ledger_rename',actor,{'old_code':code,'new_code':new_code})

    def preview_ledger_import(self, path, source=None):
        path = require_isolated_path(path,self.store.config)
        w = load_workbook(path,read_only=True,data_only=False)
        try:
            iterator = iter(w.active.iter_rows()); first = next(iterator,None)
            if not first: raise ValueError('Excel缺少表头')
            headers = [str(c.value or '').strip() for c in first]
            if (any(not h for h in headers) or len(set(headers)) != len(headers)
                    or any(h not in headers for h in ['工序代码','工序名称'])
                    or sum(h in headers for h in ('所属部门','车间或部门')) != 1):
                raise ValueError('台账表头缺失、为空或重复')
            rows=[]
            for index,cells in enumerate(iterator,2):
                if all(c.value in (None,'') for c in cells): continue
                values={h:(c.value.isoformat() if isinstance(c.value,(date,datetime)) else c.value if c.value is not None else '') for h,c in zip(headers,cells)}
                code=normalize_key(str(values.get('工序代码') or ''))
                rows.append((index,code,values,any(c.data_type in ('f','e') for c in cells)))
        finally:
            w.close()
        if source is not None:
            from backup import hash_file
            if hash_file(path)!=source['sha256']:
                raise ValueError('上传台账在预览期间已变化，请重新选择原文件')
        duplicates = Counter(code for _,code,_,_ in rows)
        with self.store.transaction() as con:
            preview=dict(preview_id=str(uuid.uuid4()),base_revision=Registry.revision(con),columns=headers,
                         new=[],same=[],conflicts=[],invalid=[],created_at=now())
            if source is not None: preview['source']=deepcopy(source)
            for index,code,values,formula in rows:
                try:
                    if duplicates[code]>1: raise ValueError('完整工序代码重复，所有重复行均阻止导入')
                    if formula: raise ValueError('公式或错误单元格不允许导入，请转为业务值')
                    old=self._get(con,code)
                    # 外部部门别名适配为本地已采用的列名，不能生成两列部门默认规则。
                    columns=json.loads(con.execute("SELECT value FROM meta WHERE key='columns'").fetchone()[0]) if con.execute('SELECT 1 FROM ledger LIMIT 1').fetchone() else headers
                    dept=values[department_column(headers)]
                    values={h:v for h,v in values.items() if h not in ('所属部门','车间或部门')}
                    values[department_column(columns)]=dept
                    row=row_value(code,values['工序名称'],dept,values.get('备注',old['note'] if old else ''),values)
                    if old:
                        # 缺少的列保留本地值；文件缺行也不删除。
                        merged=dict(old['columns']); merged.update(row['columns']); row['columns']=merged
                    for h in columns: row['columns'].setdefault(h,'')
                    entry=dict(row=row,excel_row=index)
                    if not old: preview['new'].append(entry)
                    elif {k:v for k,v in old.items() if k!='revision'}==row: preview['same'].append(entry)
                    else: preview['conflicts'].append(dict(entry,local=old))
                except (ValueError,TypeError) as exc:
                    preview['invalid'].append(dict(excel_row=index,procedure_code=code,reason=str(exc),columns=values))
            con.execute('INSERT INTO previews(preview_id,base_revision,body_json) VALUES (?,?,?)',
                        (preview['preview_id'],preview['base_revision'],dumps(preview)))
            return preview

    def apply_ledger_import(self, preview_id, overwrite_codes, actor='本机操作员'):
        actor=actor_value(actor)
        with self.store.transaction() as con:
            r=con.execute('SELECT * FROM previews WHERE preview_id=?',(preview_id,)).fetchone()
            if not r or r['applied']: raise ValueError('预览不存在或已应用，请重新预览')
            Registry.check_revision(con,r['base_revision'])
            preview=json.loads(r['body_json'])
            if not isinstance(overwrite_codes,list): raise ValueError('覆盖代码必须是列表')
            codes=set(normalize_key(c) for c in overwrite_codes)
            if not codes.issubset({e['row']['procedure_code'] for e in preview['conflicts']}): raise ValueError('只能选择预览中的冲突代码')
            changes=preview['new']+[e for e in preview['conflicts'] if e['row']['procedure_code'] in codes]
            columns=json.loads(con.execute("SELECT value FROM meta WHERE key='columns'").fetchone()[0])
            existing=con.execute('SELECT COUNT(*) FROM ledger').fetchone()[0]
            if not existing: columns=list(preview['columns'])
            imported=[h for h in preview['columns'] if h not in ('所属部门','车间或部门')]
            for h in imported+['工序代码','工序名称','备注',department_column(columns)]:
                if h not in columns: columns.append(h)
            con.execute("UPDATE meta SET value=? WHERE key='columns'",(dumps(columns),))
            for e in changes: self._put(con,e['row'],actor)
            con.execute('UPDATE previews SET applied=1 WHERE preview_id=?',(preview_id,))
            evidence={'preview_id':preview_id,'changed_codes':[e['row']['procedure_code'] for e in changes]}
            if preview.get('source'): evidence['source']=preview['source']
            Registry.record(con,'ledger_import',actor,evidence)
            return {'applied_count':len(changes),'invalid_count':len(preview['invalid']),'kept_conflicts':len(preview['conflicts'])-len(codes),'ledger_revision':Registry.revision(con)}

    def export_ledger(self, path, overwrite=False, expected_sha256=None):
        path=require_isolated_path(path,self.store.config)
        if not path.lower().endswith('.xlsx'): raise ValueError('导出文件必须为.xlsx')
        if os.path.exists(path):
            checksum=hashlib.sha256(Path(path).read_bytes()).hexdigest()
            if not overwrite:
                return dict(path=path,requires_confirmation=True,existing_sha256=checksum)
            if expected_sha256!=checksum:raise ValueError('目标文件已变化，请重新确认覆盖')
        elif overwrite:raise ValueError('目标文件已变化，请重新导出')
        with self.store.transaction() as con:
            headers=json.loads(con.execute("SELECT value FROM meta WHERE key='columns'").fetchone()[0])
            rows=[json.loads(r[0]) for r in con.execute('SELECT row_json FROM ledger ORDER BY code')]
            revision=Registry.revision(con)
        w=Workbook(); s=w.active; s.title='工序信息'
        s.append(headers)
        for row in rows:
            s.append([row['columns'].get(h,'') for h in headers])
            for c in s[s.max_row]:
                if isinstance(c.value,str): c.data_type='s'
            s.cell(s.max_row,headers.index('工序代码')+1).number_format='@'
        s.freeze_panes='A2'; s.auto_filter.ref=s.dimensions
        info=w.create_sheet('导出说明'); info.append(['导出时间',now()]); info.append(['台账修订',revision]); info.append(['范围','全部有效台账；不包含本次分配例外'])
        os.makedirs(os.path.dirname(path),exist_ok=True)
        temporary=path+'.'+uuid.uuid4().hex+'.tmp'
        try:
            w.save(temporary)
            if overwrite:
                if hashlib.sha256(Path(path).read_bytes()).hexdigest()!=expected_sha256:
                    raise ValueError('目标文件已变化，请重新确认覆盖')
                os.replace(temporary,path)
            else:
                os.link(temporary,path)
        finally:
            w.close()
            if os.path.exists(temporary): os.remove(temporary)
        return {'path':path,'row_count':len(rows),'ledger_revision':revision}


def preview_ledger_import(path): return Ledger().preview_ledger_import(path)
def apply_ledger_import(preview_id, overwrite_codes): return Ledger().apply_ledger_import(preview_id,overwrite_codes)
def export_ledger(path, overwrite=False, expected_sha256=None): return Ledger().export_ledger(path,overwrite,expected_sha256)
