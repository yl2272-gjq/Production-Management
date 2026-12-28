"""Lossless, value-only workbook backups using the ledger import headers."""
import hashlib
import json
from pathlib import Path
from openpyxl import Workbook
from backend.services.workhours_service import SHEET_CONFIG


class LedgerNotExportable(ValueError):
    def __init__(self, rows):
        self.check=dict(exportable=False,issue_count=len(rows),issues=[dict(sheet='台账',part_no=r['part_no'],op_no=r['op_no'],reason='加工类型不是 CNC / 铣床 / 钻床') for r in rows[:10]])
        super().__init__('台账含未知加工类型，无法导出可导回文件')


def export_ledger_xlsx(db,path,revision=None):
    # Connection form retained for existing manual/export callers. Background
    # callers pass materialized rows and the revision from the same snapshot.
    if hasattr(db,'execute'):
        rows=[dict(r) for r in db.execute('SELECT * FROM work_hours ORDER BY id')]
        value=db.execute("SELECT value FROM config WHERE key='auto_receive_hours_revision'").fetchone()
        revision=int(value[0]) if value else 0
    else:rows=db

    types = [cfg['work_type'] for cfg in SHEET_CONFIG.values()]
    invalid=[r for r in rows if r['work_type'] not in types]
    if invalid:raise LedgerNotExportable(invalid)
    wb=Workbook();wb.remove(wb.active);total=0;content=hashlib.sha256()
    try:
        for sheet,cfg in SHEET_CONFIG.items():
            ws=wb.create_sheet(sheet)
            columns=dict(cfg['columns'])
            if cfg['work_type']!='CNC':columns.update({'装夹工时':'setup_time','一板几件':'parts_per_fixture'})
            ws.append(list(columns))
            total_row=1
            content.update(sheet.encode('utf8'))
            for row in sorted((r for r in rows if r['work_type']==cfg['work_type']),key=lambda r:(r['part_no'] or '',r['op_no'] or '',r['id'])):
                content.update(json.dumps([row[f] for f in columns.values()],ensure_ascii=False,separators=(',',':')).encode('utf8'))
                # Explicit string cells prevent formula execution for literal ledger text.
                total_row+=1
                for col,field in enumerate(columns.values(),1):
                    value=row[field] if row[field] is not None else ''
                    # Excel numeric serialization uses 16 significant digits. Preserve
                    # wider IEEE values as decimal text, accepted by the unchanged importer.
                    if isinstance(value,float) and float(format(value,'.16g'))!=value:value=repr(value)
                    cell=ws.cell(total_row,col)
                    cell.value=value
                    if isinstance(value,str):cell.data_type='s'
                total+=1
        wb.save(path)
    finally:wb.close()
    return dict(rows=total,sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest(),content_sha256=content.hexdigest(),revision=revision or 0)


def validate_ledger_export(path,expected_rows,existing_rows=None):
    """Use the import parser and pure comparison against the exported snapshot."""
    from backend.services.hours_import_service import compare_work_hours_import,_excel_values
    if existing_rows is None:
        from backend.database import get_db
        with get_db() as db:existing_rows=[dict(r) for r in db.execute('SELECT * FROM work_hours ORDER BY id')]
    entries,reports,diagnostics=_excel_values(path)
    preview=compare_work_hours_import(entries,reports,diagnostics,existing_rows,'initialize',
        preview_id='',file_path=path,source_hash='',warnings=[])
    valid=not any(preview[k] for k in ('new','conflicts','input_conflicts','diagnostics','errors')) and len(preview['same'])==expected_rows
    problems={}
    def add(entry,reason):
        row=entry.get('row') or {}
        for number in entry.get('rows') or [0]:
            problems.setdefault((entry.get('sheet','台账'),number),dict(sheet=entry.get('sheet','台账'),part_no=row.get('part_no',''),op_no=row.get('op_no',''),reason=reason))
    if not valid:
        for diagnostic in preview['diagnostics']:
            for entry in diagnostic.get('sources') or [diagnostic]:add(entry,diagnostic['message'])
        for key in ('new','conflicts'):
            for entry in preview[key]:add(entry,'导出值与当前台账不相同')
        for group in preview['input_conflicts']:
            for entry in group['options']:add(entry,group['message'])
        if not problems:add({},'导出行数与当前台账不一致')
    return dict(exportable=valid,issues=list(problems.values())[:10],issue_count=len(problems))
