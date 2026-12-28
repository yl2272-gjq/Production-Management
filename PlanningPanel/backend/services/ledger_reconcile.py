"""Write a value-only report from a saved append preview and its audit history."""
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from ntpath import basename

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from backend.services.hours_import_service import _key


BEIJING = timezone(timedelta(hours=8))
APPEND_ONLY = '核对结果只用于从 Excel 追加的预览'
UNKNOWN_TYPE = '加工类型不是 CNC / 铣床 / 钻床，未放进“系统有”表'
SETUP_INSTRUCTIONS = '铣床、钻床表需要在‘一板几件’后加一列‘装夹工时’（只需加一次）'
SHEET_ORDER = ('CNC工时', '铣床工时', '钻床工时')
IDENTITY = ('product_no', 'part_no', 'part_name', 'op_no', 'op_content')
HOURS = ('prep_time', 'process_time', 'setup_time', 'parts_per_fixture')
SYSTEM_SHEETS = {'CNC': '系统有-CNC', '铣床': '系统有-铣床', '钻床': '系统有-钻床'}
SYSTEM_HEADERS = {
    'CNC': ('产品号', '零件号', '零件名', '工序号', '工序内容', '准备时间', '工序工时', '装夹工时', '一板几件', None, '来源'),
    '铣床': ('产品号', '零件号', '零件名称', '工序号', '工序内容', '准备工时', '新准备工时',
           '工序工时', '新工序工时', '一板几件', '装夹工时', None, '来源'),
    '钻床': ('产品号', '零件号', '零件名', '工序号', '工序内容', '准备工时', '新准备工时',
           '工序工时', '新工序工时', '一板几件', '装夹工时', None, '来源'),
}
LABELS = {
    'product_no': '产品号', 'part_no': '零件号', 'part_name': '零件名', 'op_no': '工序号',
    'op_content': '工序内容', 'prep_time': '准备工时', 'process_time': '工序工时',
    'setup_time': '装夹工时', 'parts_per_fixture': '一板几件', 'work_type': '加工类型',
}


def _format_rows(rows):
    numbers = iter(sorted(set(rows)))
    first = last = next(numbers, None)
    if first is None:
        return ''
    blocks = []
    for number in numbers:
        if number != last + 1:
            blocks.append(f'{first}—{last}' if last - first >= 2 else ','.join(map(str, range(first, last + 1))))
            first = number
        last = number
    blocks.append(f'{first}—{last}' if last - first >= 2 else ','.join(map(str, range(first, last + 1))))
    return ','.join(blocks)


def _sources_by_sheet(sources):
    sheets = defaultdict(list)
    for source in sources:
        sheets[source.get('sheet')].append(source)
    for sheet in (*SHEET_ORDER, *(name for name in sheets if name not in SHEET_ORDER)):
        if sheet in sheets:
            yield sheet, sheets[sheet]


def _grouped_content(sources, describe, separator=' '):
    rows_by_content = defaultdict(list)
    for source in sources:
        detail = describe(source.get('row') or {})
        if detail:
            rows_by_content[detail].extend(source['rows'])
    return '；'.join(
        f'行 {_format_rows(rows)}{separator}{detail}' if rows else detail
        for detail, rows in sorted(rows_by_content.items(), key=lambda item: min(item[1], default=0))
    )


def _describe_fields(row, fields):
    return '；'.join(f'{LABELS[f]}：{row[f] if row[f] is not None else "空"}' for f in fields if f in row)


def _red_rows(preview):
    names = {'part_name_conflict': 'part_name', 'operation_name_conflict': 'op_content'}
    for diagnostic in preview['diagnostics']:
        field = names.get(diagnostic['code'])
        for sheet, sources in _sources_by_sheet(diagnostic['sources'] or [diagnostic]):
            part_no = diagnostic.get('part_no') or ((sources[0].get('row') or {}).get('part_no'))
            rows = _format_rows(n for source in sources for n in source['rows'])
            if field:
                content = _grouped_content(sources, lambda row: f'“{row.get(field, "")}”', separator='')
                if field == 'op_content':
                    content = f'工序 {diagnostic["op_no"]}：{content}'
            else:
                content = _grouped_content(sources, lambda row: _describe_fields(row, LABELS))
            yield diagnostic['message'], part_no, sheet, rows, content
    for group in preview['input_conflicts']:
        for sheet, options in _sources_by_sheet(group['options']):
            rows = _format_rows(n for option in options for n in option['rows'])
            content = _grouped_content(options, lambda row: _describe_fields(row, group['differences']))
            yield group['message'], options[0]['row']['part_no'], sheet, rows, content


def _manual_origins(db, wanted):
    origins = {}
    if not wanted:
        return origins
    changes = db.execute('''
        SELECT c.part_no, c.op_no, c.work_type, b.source_json
        FROM work_hours_changes AS c
        JOIN work_hours_change_batches AS b ON b.batch_id = c.batch_id
        WHERE c.action = 'add' AND b.kind = 'manual_create'
        ORDER BY c.id DESC
    ''')
    for part_no, op_no, work_type, source_json in changes:
        key = part_no, op_no, work_type
        if key in wanted and key not in origins:
            origins[key] = '填写工时' if json.loads(source_json).get('page') == 'plan' else '系统新增'
            if len(origins) == len(wanted):
                break
    return origins


def build_reconcile_xlsx(preview: dict, db, path) -> dict:
    if preview.get('mode') != 'append':
        raise ValueError(APPEND_ONLY)

    wb = Workbook(write_only=True)
    written = Counter()

    def append(sheet, values):
        cells = []
        for value in values:
            if isinstance(value, str):
                cell = WriteOnlyCell(sheet, value=value)
                cell.data_type = 's'
                cells.append(cell)
            else:
                cells.append(value)
        sheet.append(cells)
        written[sheet.title] += 1

    try:
        info = wb.create_sheet('说明')
        system = {kind: wb.create_sheet(title) for kind, title in SYSTEM_SHEETS.items()}
        for kind, sheet in system.items():
            append(sheet, SYSTEM_HEADERS[kind])
        added = wb.create_sheet('Excel有系统没有')
        append(added, ('表', '行号', '零件号', '零件名', '工序号', '工序内容', '准备', '工序', '装夹', '一板几件'))
        different = wb.create_sheet('两边不同')
        append(different, ('零件号', '工序号', '加工类型', '项目', '系统值', 'Excel 值', 'Excel 表/行', '以谁为准'))
        red = wb.create_sheet('红字问题')
        append(red, ('问题', '零件号', '表', '行', '内容'))

        wanted = {_key(row) for row in preview['absent'] if row['work_type'] in system}
        origins = _manual_origins(db, wanted)
        unknown = 0
        for row in preview['absent']:
            kind = row['work_type']
            if kind not in system:
                unknown += 1
                content = _describe_fields(row, ('part_name', 'op_no', 'op_content', 'work_type'))
                append(red, (UNKNOWN_TYPE, row['part_no'], None, None, f'{content}；本地 ID：{row["id"]}'))
                continue
            identity = tuple(row[f] for f in IDENTITY)
            prep, process, setup, pieces = (row[f] for f in HOURS)
            values = ((prep, process, setup, pieces, None) if kind == 'CNC'
                      else (prep, prep, process, process, pieces, setup, None))
            append(system[kind], (*identity, *values, origins.get(_key(row), '导入')))

        for entry in preview['new']:
            rows = entry['rows']
            row_number = rows[0] if len(rows) == 1 else ','.join(map(str, sorted(set(rows))))
            append(added, (entry['sheet'], row_number, *(entry['row'][f] for f in (*IDENTITY[1:], *HOURS))))
        for entry in preview['conflicts']:
            row, local = entry['row'], entry['local']
            source = f'{entry["sheet"]} 行 {_format_rows(entry["rows"])}'
            for field, label in LABELS.items():
                if row[field] != local[field]:
                    append(different, (row['part_no'], row['op_no'], row['work_type'], label,
                                       local[field], row[field], source, None))
        for row in _red_rows(preview):
            append(red, row)

        counts = {title: written[title] - 1 for title in wb.sheetnames[1:]}
        for entry in (
            ('核对时间', datetime.now(BEIJING).strftime('%Y-%m-%d %H:%M:%S')),
            ('Excel 文件名', basename(preview.get('source_filename') or preview['file_path'])),
            ('预览号', preview['preview_id']),
            ('系统台账条数', preview['impact']['old_count']),
            (SETUP_INSTRUCTIONS,),
            (),
            ('工作表', '条数', '谁处理'),
        ):
            append(info, entry)
        for title, handler in zip(counts, ('文员补进 Excel',) * 3 + ('生产经理确认追加', '两人定', '文员改 Excel')):
            append(info, (title, counts[title], handler))
        append(info, ('未知加工类型', unknown))
        wb.save(path)
        return {'说明': written[info.title] - 2, **counts}
    finally:
        wb.close()
