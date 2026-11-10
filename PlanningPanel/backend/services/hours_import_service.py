"""Workbook diagnostics, explicit choices and atomic ledger initialization."""
import hashlib
import json
import logging
import math
from collections import defaultdict
from pathlib import Path
from uuid import uuid4

from backend.database import get_db, serialized
from backend.runtime_config import get_config
from backend.utils.normalize import normalize_key, normalize_text

FIELDS = ('product_no','part_no','part_name','op_no','op_content','prep_time','process_time',
          'setup_time','parts_per_fixture','work_type')


def _hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _key(row):
    return (normalize_key(row['part_no']), normalize_key(str(row['op_no'])), row['work_type'])


def _signature(row):
    return tuple(row[f] for f in FIELDS)


def _json_ready(value):
    """Invalid Excel values remain visible in diagnostics, never break the preview JSON."""
    if isinstance(value,dict):return {k:_json_ready(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)):return [_json_ready(v) for v in value]
    if isinstance(value,float):return value if math.isfinite(value) else str(value)
    if value is None or isinstance(value,(str,int,bool)):return value
    return str(value)


def _diagnostic(code, message, entries, **extra):
    first=entries[0] if entries else {}
    return dict(code=code,message=message,sheet=first.get('sheet'),
                rows=sorted({n for e in entries for n in e.get('rows',[])}),
                sources=[dict(sheet=e.get('sheet'),rows=e.get('rows',[]),row=e.get('row')) for e in entries],**extra)


def _excel_values(file_path):
    from backend.services.workhours_service import SHEET_CONFIG
    from backend.utils.excel_utils import read_sheet_data
    from openpyxl import load_workbook
    with_names=load_workbook(file_path,read_only=True,data_only=True)
    try: names=list(with_names.sheetnames)
    finally: with_names.close()
    entries=[];reports=[];diagnostics=[];identity_rows=[]
    for sheet,cfg in SHEET_CONFIG.items():
        if sheet not in names:
            reports.append(dict(sheet=sheet,status='missing',count=0));continue
        headers,raw=read_sheet_data(file_path,sheet)
        columns={field:header for header,field in cfg['columns'].items()}
        optional=[]
        if cfg['work_type']!='CNC':
            for header,field in (('装夹工时','setup_time'),('一板几件','parts_per_fixture')):
                if header in headers:columns[field]=header;optional.append(header)
        required=('part_no','part_name','op_no','op_content','prep_time','process_time')
        missing=[columns[f] for f in required if columns[f] not in headers]
        reports.append(dict(sheet=sheet,status='invalid' if missing else 'read',count=len(raw),missing_columns=missing,optional_columns=optional))
        if missing:
            diagnostics.append(_diagnostic('missing_columns','工作表缺少必需列：'+ '、'.join(missing),[dict(sheet=sheet,rows=[1])]))
            continue
        for source in raw:
            row={f:source.get(columns.get(f,''),cfg['defaults'].get(f,'')) for f in FIELDS[:-1]}
            row['work_type']=cfg['work_type']
            if cfg['work_type']!='CNC':
                for f in ('setup_time','parts_per_fixture'):
                    if row[f] is None or isinstance(row[f],str) and not row[f].strip():row[f]=cfg['defaults'][f]
            # Historical sheets define blank fixture count as one piece, not a zero-hour row.
            if row['parts_per_fixture'] in (None,''):row['parts_per_fixture']=cfg['defaults'].get('parts_per_fixture',1)
            for f in ('product_no','part_no','part_name','op_no','op_content'):
                value=row[f]
                if f=='op_no' and isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value) and float(value).is_integer(): value=str(int(value))
                row[f]=('' if value is None else str(value))
                row[f]=(normalize_key if f in ('part_no','op_no') else normalize_text)(row[f])
            entry=dict(row=row,sheet=sheet,rows=[source['_excel_row']])
            # Identity conflicts must include rows whose hours are invalid too.
            identity_rows.append(entry)
            blanks=[columns[f] for f in required if source.get(columns[f]) is None or
                    (isinstance(source.get(columns[f]),str) and not source[columns[f]].strip())]
            if blanks:
                diagnostics.append(_diagnostic('missing_value','行缺少必填值：'+'、'.join(blanks),[entry]));continue
            try:
                nums=[]
                for f in ('prep_time','process_time','setup_time','parts_per_fixture'):
                    value=row[f]
                    if isinstance(value,bool) or value in ('',None):raise ValueError()
                    nums.append(float(value))
                if any(not math.isfinite(n) or n<0 for n in nums) or nums[3]<1 or not nums[3].is_integer():raise ValueError()
                for f,num in zip(('prep_time','process_time','setup_time'),nums):row[f]=num
                row['parts_per_fixture']=int(nums[3])
            except (ValueError,TypeError,OverflowError):
                diagnostics.append(_diagnostic('invalid_hours','工时须非负有限，一板几件须正整数；请维护Excel',[entry]));continue
            entries.append(entry)
    reports.extend(dict(sheet=s,status='unknown',count=0) for s in names if s not in SHEET_CONFIG)
    if not any(r['status']=='read' for r in reports):
        diagnostics.append(_diagnostic('no_supported_sheet','未找到有效支持表：CNC工时、铣床工时、钻床工时',[]))
    by_part=defaultdict(list);by_op=defaultdict(list)
    for entry in identity_rows:
        row=entry['row']
        if row['part_no']:by_part[row['part_no']].append(entry)
        if row['part_no'] and row['op_no']:by_op[_key(row)].append(entry)
    blocked=set()
    for part,group in by_part.items():
        if len({normalize_key(e['row']['part_name']) for e in group if e['row']['part_name']})>1:
            blocked.add(part)
            diagnostics.append(_diagnostic('part_name_conflict','同图号不同零件名，请先统一Excel零件名称',group,part_no=part))
    for key,group in by_op.items():
        if len({normalize_key(e['row']['op_content']) for e in group if e['row']['op_content']})>1:
            blocked.add(key[0])
            diagnostics.append(_diagnostic('operation_name_conflict','同工序号不同工序，请检查并维护工时台账',group,part_no=key[0],op_no=key[1],work_type=key[2]))
    return [e for e in entries if e['row']['part_no'] not in blocked],reports,diagnostics


def _snapshot(db):
    rows=[dict(r) for r in db.execute('SELECT * FROM work_hours ORDER BY id')]
    digest=hashlib.sha256(json.dumps(rows,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()
    return rows,digest


def _zero_hours_warnings(file_path):
    from openpyxl import load_workbook
    values=load_workbook(file_path,read_only=True,data_only=True)
    formulas=load_workbook(file_path,read_only=True,data_only=False)
    warnings=[]
    try:
        for name in ('铣床工时','钻床工时'):
            if name not in values.sheetnames:continue
            headers=next(values[name].iter_rows(values_only=True),())
            if not all(h in headers for h in ('新准备工时','新工序工时')):continue
            indices=[headers.index(h) for h in ('新准备工时','新工序工时')]
            count=zero=missing=0
            for cached,raw in zip(values[name].iter_rows(min_row=2,values_only=True),formulas[name].iter_rows(min_row=2)):
                if not any(v is not None and (not isinstance(v,str) or v.strip()) for v in cached):continue
                count+=1
                for i in indices:
                    if raw[i].data_type=='f' and cached[i] is None:missing+=1
                try:is_zero=all(not isinstance(cached[i],bool) and cached[i] is not None and float(cached[i])==0 for i in indices)
                except (TypeError,ValueError,OverflowError):is_zero=False
                zero+=int(is_zero)
            if missing or count and zero/count>=0.9:
                warnings.append(dict(sheet=name,reason='公式无计算结果' if missing else '整列为 0',
                    message='铣床/钻床工时疑似未计算（公式无结果或整列为 0），请用 Excel 打开台账、保存后再导入'))
    finally:values.close();formulas.close()
    return warnings


def _preview_path(preview_id):
    if not isinstance(preview_id,str) or len(preview_id)!=32 or any(c not in '0123456789abcdef' for c in preview_id):
        raise ValueError('导入预览不存在，请重新预览')
    return Path(get_config()['upload_dir'])/('hours-preview-'+preview_id+'.json')


def preview_work_hours_import(file_path,mode='append',persist=True):
    if mode not in ('append','initialize'):raise ValueError('请选择追加或初始化模式')
    source_hash=_hash(file_path)
    entries,reports,diagnostics=_excel_values(file_path)
    warnings=_zero_hours_warnings(file_path)
    if _hash(file_path)!=source_hash:raise ValueError('Excel文件已变化，请重新预览')
    with get_db() as db:local=[dict(r) for r in db.execute("SELECT * FROM work_hours ORDER BY id")]
    result=compare_work_hours_import(entries,reports,diagnostics,local,mode,
        preview_id=uuid4().hex,file_path=str(Path(file_path).resolve()),source_hash=source_hash,warnings=warnings)
    if persist:
        path=_preview_path(result['preview_id']);path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(result,ensure_ascii=False,allow_nan=False),encoding='utf-8')
    return result


def compare_work_hours_import(entries,reports,diagnostics,local,mode,*,preview_id,file_path,source_hash,warnings):
    """Pure preview comparison against caller-owned ledger rows; no DB or file I/O."""
    diagnostics=list(diagnostics)
    digest=hashlib.sha256(json.dumps(local,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()
    local_keys=defaultdict(list);local_parts=defaultdict(list)
    for row in local:
        local_keys[_key(row)].append(row);local_parts[normalize_key(row['part_no'])].append(row)
    blocked=set()
    if mode=='append':
        for e in entries:
            row=e['row'];part=row['part_no'];matches=local_keys[_key(row)]
            mismatch=any(normalize_key(r['part_name'] or '')!=normalize_key(row['part_name']) for r in local_parts[part])
            mismatch=mismatch or any(normalize_key(r['op_content'] or '')!=normalize_key(row['op_content']) for r in matches)
            if mismatch and part not in blocked:
                blocked.add(part)
                diagnostics.append(_diagnostic('local_name_conflict','Excel与旧台账零件名或工序名不同；请维护Excel后重新初始化，不自动改旧名',[e],local_ids=[r['id'] for r in local_parts[part]],local_rows=local_parts[part]))
    groups=defaultdict(list);duplicate_rows=0
    for entry in entries:
        if entry['row']['part_no'] not in blocked:groups[_key(entry['row'])].append(entry)
    result=dict(preview_id=preview_id,mode=mode,file_path=str(file_path),file_sha256=source_hash,
                base_digest=digest,new=[],same=[],conflicts=[],input_conflicts=[],sheets=reports,
                diagnostics=diagnostics,errors=[],duplicate_rows=0,absent=[],can_initialize=False,zero_hours_warning=warnings)
    seen_keys=set()
    for key,group in groups.items():
        unique={}
        for entry in group:
            sig=_signature(entry['row'])
            if sig in unique:
                duplicate_rows+=1;unique[sig]['rows'].extend(entry['rows'])
            else:unique[sig]=dict(entry,rows=list(entry['rows']))
        options=list(unique.values());matches=local_keys[key]
        if len(matches)>1:
            diagnostics.append(_diagnostic('local_duplicates','本地存在重复匹配，请核查具体记录ID；相关键保留旧值',group,local_ids=[r['id'] for r in matches],local_rows=matches))
            continue
        seen_keys.add(key)
        for option in options:
            option['option_id']=hashlib.sha256(json.dumps(_signature(option['row']),ensure_ascii=False).encode('utf-8')).hexdigest()
            if not matches:option['action']='new'
            else:
                option['local']=matches[0]
                option['action']='same' if all(matches[0][f]==option['row'][f] for f in FIELDS) else 'conflicts'
                if mode=='initialize' and option['action']=='conflicts':option['action']='new'
        if len(options)>1:
            choice_id=hashlib.sha256(json.dumps(key,ensure_ascii=False).encode('utf-8')).hexdigest()
            diffs=[f for f in FIELDS if len({o['row'][f] for o in options})>1]
            result['input_conflicts'].append(dict(choice_id=choice_id,options=options,differences=diffs,message='同号同名参数不同，请人工选择整组参数并维护Excel；默认不覆盖'))
        else:result[options[0]['action']].append(options[0])
    # Report absence by the full identity; never delete in append mode.
    input_keys={_key(e['row']) for e in entries}
    result['absent']=[r for r in local if _key(r) not in input_keys]
    read_types={SHEET_WORK_TYPES[r['sheet']] for r in reports if r['status']=='read'}
    result['impact']=dict(old_count=len(local),replacement_count=len(result['new'])+len(result['same'])+len(result['input_conflicts']),
                          removed_count=len(local),absent_count=len(result['absent']),
                          old_types={t:sum(r['work_type']==t for r in local) for t in sorted({r['work_type'] for r in local})},
                          missing_types=sorted({r['work_type'] for r in local}-read_types))
    result['duplicate_rows']=duplicate_rows
    result['errors']=[d['message'] for d in diagnostics]
    result['can_initialize']=mode=='initialize' and not diagnostics and bool(result['new'] or result['same'] or result['input_conflicts'])
    result=_json_ready(result)
    return result


SHEET_WORK_TYPES={'CNC工时':'CNC','铣床工时':'铣床','钻床工时':'钻床'}


def _backup_ledger(preview_id,mode='initialize'):
    from backend.database import DB_PATH
    from backend.services.migrations import backup_database
    target=Path(get_config()['backup_dir'])/('workhours-before-'+mode+'-'+preview_id+'-'+uuid4().hex+'.db')
    backup_database(DB_PATH,target)
    return str(target)


@serialized
def apply_work_hours_import(preview_id,overwrite_ids,choices=None,confirm_initialize=False,
                           acknowledge_missing_types=False,expected_mode=None,
                           prepare_only=False,require_prepared=False,acknowledge_zero_hours=False):
    path=_preview_path(preview_id)
    if type(confirm_initialize) is not bool or type(acknowledge_missing_types) is not bool:raise ValueError('初始化确认必须为明确布尔值')
    if type(acknowledge_zero_hours) is not bool:raise ValueError('工时警告确认必须为明确布尔值')
    if not isinstance(overwrite_ids,list) or any(type(i) is not int for i in overwrite_ids):raise ValueError('覆盖记录ID必须为整数列表')
    if choices is None:choices={}
    if not isinstance(choices,dict) or any(not isinstance(k,str) or not isinstance(v,str) for k,v in choices.items()):raise ValueError('请提供本次预览中的稳定工时选择')
    selected=set(overwrite_ids)
    payload=dict(overwrite_ids=sorted(selected),choices=choices,confirm_initialize=bool(confirm_initialize),acknowledge_missing_types=bool(acknowledge_missing_types),acknowledge_zero_hours=acknowledge_zero_hours)
    with get_db() as db:
        key='workhours_import:'+preview_id
        receipt=db.execute('SELECT value FROM config WHERE key=?',(key,)).fetchone()
        if receipt:
            saved=json.loads(receipt['value'])
            saved['payload'].setdefault('acknowledge_zero_hours',False)
            if saved['payload']!=payload or (expected_mode and saved['mode']!=expected_mode):raise ValueError('已应用预览的模式或选择不可改变，请重新预览')
            return saved['result']
        if not path.is_file():raise ValueError('导入预览不存在，请重新预览')
        p=json.loads(path.read_text(encoding='utf-8'));mode=p['mode']
        if p.get('zero_hours_warning') and not acknowledge_zero_hours:raise ValueError('请核查铣床/钻床工时警告并明确确认')
        if expected_mode and mode!=expected_mode:raise ValueError('导入模式不一致，请重新预览')
        if prepare_only and mode!='initialize':raise ValueError('只有初始化预览可以先备份')
        if _snapshot(db)[1]!=p['base_digest']:raise ValueError('本地工时已变化，请重新预览后选择')
        if not Path(p['file_path']).is_file() or _hash(p['file_path'])!=p['file_sha256']:raise ValueError('Excel文件已变化或不存在，请重新预览')
        groups={g['choice_id']:g for g in p['input_conflicts']}
        if not set(choices).issubset(groups):raise ValueError('选择不属于本次预览')
        inserts=list(p['new']);conflicts=list(p['conflicts']);same=list(p['same'])
        for choice_id,option_id in choices.items():
            option=next((o for o in groups[choice_id]['options'] if o['option_id']==option_id),None)
            if option is None:raise ValueError('工时选项已变化，请重新预览')
            {'new':inserts,'same':same,'conflicts':conflicts}[option['action']].append(option)
        if not selected.issubset({e['local']['id'] for e in conflicts}):raise ValueError('只能覆盖本次预览所选参数中明确勾选的冲突记录')
        backup_path=None
        if mode=='initialize':
            inserts+=same
            if not prepare_only and not confirm_initialize:raise ValueError('初始化须完整预览、备份并明确确认后替换')
            if not p['can_initialize'] or len(choices)!=len(groups):raise ValueError('初始化校验未全部通过或工时冲突未全部选择；旧台账保持不变')
            if selected:raise ValueError('初始化不使用覆盖ID')
            if p['impact']['missing_types'] and not acknowledge_missing_types:raise ValueError('文件缺少旧台账加工类型的工作表，请核查影响并明确确认')
            binding=dict(file_sha256=p['file_sha256'],base_digest=p['base_digest'],choices=choices,
                         acknowledge_missing_types=acknowledge_missing_types,acknowledge_zero_hours=acknowledge_zero_hours)
            ready_key='workhours_initialize_ready:'+preview_id
            saved=db.execute('SELECT value FROM config WHERE key=?',(ready_key,)).fetchone()
            ready=json.loads(saved['value']) if saved else None
            valid=ready and ready['binding']==binding and Path(ready['result']['backup_path']).is_file()
            if valid:valid=_hash(ready['result']['backup_path'])==ready['result']['backup_sha256']
            if valid:backup_path=ready['result']['backup_path']
            elif require_prepared and not prepare_only:
                raise ValueError('初始化备份未准备或已变化，请重新备份后确认')
            else:backup_path=_backup_ledger(preview_id)
            if prepare_only:
                result=dict(mode=mode,preview_id=preview_id,backup_path=backup_path,backup_sha256=_hash(backup_path))
                db.execute('INSERT OR REPLACE INTO config(key,value) VALUES (?,?)',
                           (ready_key,json.dumps(dict(binding=binding,result=result),ensure_ascii=False)))
                return result
        if mode=='append':backup_path=_backup_ledger(preview_id,'append')
        db.execute('BEGIN IMMEDIATE')
        if _snapshot(db)[1]!=p['base_digest']:raise ValueError('本地工时已变化，请重新预览')
        before=[dict(r) for r in db.execute('SELECT * FROM work_hours')]
        if mode=='initialize':
            for old in db.execute('SELECT * FROM work_hours ORDER BY id').fetchall():
                db.execute('INSERT OR IGNORE INTO config(key,value) VALUES (?,?)',('workhours_archive:'+str(old['id']),json.dumps(dict(row=dict(old),preview_id=preview_id,file_sha256=p['file_sha256']),ensure_ascii=False)))
            # AUTOINCREMENT sequence remains intact; historic IDs are never recycled.
            db.execute('DELETE FROM work_hours')
        for e in inserts:
            db.execute('INSERT INTO work_hours ('+','.join(FIELDS)+') VALUES ('+','.join('?' for _ in FIELDS)+')',tuple(e['row'][f] for f in FIELDS))
        for e in conflicts:
            if e['local']['id'] in selected:
                db.execute('UPDATE work_hours SET '+','.join(f+'=?' for f in FIELDS)+",updated_at=datetime('now','localtime') WHERE id=?",tuple(e['row'][f] for f in FIELDS)+(e['local']['id'],))
        from backend.services.ledger_changes import record_batch
        counts=record_batch(db,mode,dict(file=Path(p['file_path']).name,sha256=p['file_sha256']),
                            before,[dict(r) for r in db.execute('SELECT * FROM work_hours')])
        if any(counts.values()):
            from backend.services.automatic_tasks import hours_changed
            hours_changed(db)
        result=dict(mode=mode,imported=len(inserts),updated=len(selected),same_count=len(same),duplicate_rows=p['duplicate_rows'],
                    kept_conflicts=len(conflicts)-len(selected),unresolved_choices=len(groups)-len(choices),sheets=p['sheets'],errors=p['errors'],diagnostics=p['diagnostics'],backup_path=backup_path)
        db.execute('INSERT INTO config(key,value) VALUES (?,?)',(key,json.dumps(dict(payload=payload,mode=mode,result=result),ensure_ascii=False)))
    try:
        if path.exists():path.rename(path.with_suffix('.applied.json'))
    except OSError:
        logging.getLogger(__name__).warning('工时已导入，预览归档失败；回执已保存',exc_info=True)
    return result


def seed_work_hours_from_excel(file_path,preview_id=None,choices=None,confirm=False,acknowledge_missing_types=False):
    """Compatibility entry now previews; confirmed replacement must bind that preview."""
    if preview_id is None:return preview_work_hours_import(file_path,mode='initialize')
    return apply_work_hours_import(preview_id,[],choices,confirm,acknowledge_missing_types,expected_mode='initialize')


def import_work_hours_from_excel(file_path):
    p=preview_work_hours_import(file_path)
    return apply_work_hours_import(p['preview_id'],[])
