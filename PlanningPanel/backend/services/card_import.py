"""Manual collection of cumulative CardParser snapshots; batch hours stay local."""
import json
import hashlib
import math
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from backend.database import get_db, read_db, serialized
from backend.exchange_v1 import PublicationError, read_publication, normalize_key, make_card_op_id, validate_card_projection, immutable_card_projection, card_assignment_evidence
from backend.runtime_config import get_config, require_isolated_path
from backend.exchange_v2 import read_publication,card_projection,lifecycle,compare_lifecycle,INITIAL

UNITS = ('JJ','HGX','PQ','CG','ZL')
WORK_TYPES = ('CNC','铣床','钻床')
CONFLICT = '工艺流程卡解析出现极端小概率问题：请联系刘亚邦'
_IMPORT_LOCK=threading.Lock()

def dumps(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))

def normalize_name(value):
    return ''.join(c for c in value if not c.isspace()).replace('（','(').replace('）',')')

def _positive_quantity(value):
    if not isinstance(value,str):
        raise ValueError('卡数量必须为十进制字符串')
    try:
        qty=Decimal(value)
    except InvalidOperation:
        raise ValueError('无效卡数量')
    if not qty.is_finite() or qty<=0:
        raise ValueError('卡数量必须为正有限值')
    return qty

def _read_cards(root):
    package=read_publication(root,'current.json')
    if 'packages' not in package:
        raise ValueError('必须使用CardParser六包总指针')
    roles={}
    for part in package['packages']:
        if len(part['files'])!=1:
            raise ValueError('卡目录/任务包必须包含一份JSON')
        name,raw=next(iter(part['files'].items()))
        data=json.loads(raw.decode('utf-8'))
        if not isinstance(data,dict) or type(data.get('schema_version')) is not int or data['schema_version']!=part['manifest']['schema_version']:
            raise ValueError('不支持的任务内容版本')
        role='catalog' if name.startswith('流程卡目录/versions/') else data.get('unit_code')
        expected='流程卡目录/versions/' if role=='catalog' else '生产任务/%s/versions/'%role
        if role not in ('catalog',)+UNITS or role in roles or not name.startswith(expected):
            raise ValueError('六包角色重复或路径不一致')
        roles[role]=data
    if set(roles)!=set(('catalog',)+UNITS):
        raise ValueError('缺少卡目录或单位任务')
    pointer=package['pointer']
    manifest=package['packages'][0]['manifest']
    version={key:manifest[key] for key in ('publication_id','generation','publisher_instance_id','published_at')}
    cards=roles['catalog'].get('cards')
    if not isinstance(cards,list): raise ValueError('卡目录格式错误')
    seen_sfc=set();seen_ops=set();expected={u:{} for u in UNITS}
    for original in cards:
        card=card_projection(original,package['pointer']['schema_version'])
        if card['sfc'] in seen_sfc: raise ValueError('重复SFC')
        seen_sfc.add(card['sfc'])
        for op in card['operations']:
            if op['card_op_id'] in seen_ops: raise ValueError('重复卡工序身份')
            seen_ops.add(op['card_op_id'])
            expected[op['unit_code']].setdefault(card['sfc'],[]).append(op['card_op_id'])
    for unit in UNITS:
        data=roles[unit]
        if data.get('task_publication_id')!=pointer['publication_id'] or type(data.get('task_generation')) is not int or data['task_generation']!=pointer['generation']:
            raise ValueError('任务内容与总指针版本不一致')
        entries=data.get('cards');actual={}
        if not isinstance(entries,list): raise ValueError('单位任务格式错误')
        for item in entries:
            if not isinstance(item,dict) or not isinstance(item.get('sfc'),str) or item['sfc'] in actual or not isinstance(item.get('card_op_ids'),list):
                raise ValueError('单位卡任务重复/格式错误')
            actual[item['sfc']]=item['card_op_ids']
        if actual!=expected[unit]: raise ValueError('单位任务与卡目录路线不一致: '+unit)
    checksums={f['path']:f['sha256'] for p in package['packages'] for f in p['manifest']['files']}
    return cards,version,checksums,package['pointer']['schema_version']

def _source(con):
    row=con.execute("SELECT value FROM config WHERE key='card_import_source'").fetchone()
    return json.loads(row[0]) if row else dict(state='never_connected',version=None,error=None)


def check_source_control(incoming, control):
    """Compare adopted evidence to the independent pre-restore CP watermark."""
    if not control or not control.get('version'):return
    old=control['version'];new=incoming.get('version')
    if (not new or new['publisher_instance_id']!=old['publisher_instance_id'] or
            new['generation']<old['generation'] or incoming.get('schema_version',1)<control.get('schema_version',1)):
        raise ValueError('流程卡落后已保存源卡高水位或来源/schema不符；请找回可信最新六包并手动采集后重新核查')
    if new['generation']==old['generation'] and (new!=old or incoming.get('checksums')!=control.get('checksums')):
        raise ValueError('流程卡同代次与已保存控制证据冲突，保留当前数据')
    previous=control.get('catalog_baseline');current=incoming.get('catalog_baseline')
    if previous:
        if not current:raise ValueError('流程卡缺少完整控制基线，请重新采集可信六包')
        for sfc,known in previous['cards'].items():
            row=current['cards'].get(sfc)
            if not row or any(row[k]!=known[k] for k in ('projection','assignment')):
                raise ValueError('流程卡内容/分配与恢复控制证据不符，保留当前数据')
            compare_lifecycle(known.get('lifecycle',INITIAL),row.get('lifecycle',INITIAL))

def _save_source(con,state):
    version=dumps(state.get('version'))
    saved=con.execute("SELECT value FROM config WHERE key='card_import_plan_version'").fetchone()
    if not saved or saved[0]!=version:
        con.execute("INSERT OR REPLACE INTO config(key,value) VALUES ('card_import_plan_version',?)",(version,))
    con.execute("INSERT OR REPLACE INTO config(key,value) VALUES ('card_import_source',?)",(dumps(state),))
    con.execute("INSERT OR REPLACE INTO config(key,value) VALUES ('card_import_status',?)",(dumps({k:v for k,v in state.items() if k not in ('checksums','catalog_baseline','drawing_conflicts')}),))


def _catalog_baseline(state,cards,version,checksums):
    """Internal full-directory memory; only the caller's adoption transaction saves it."""
    def digest(value):
        raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()
    fingerprints={c['sfc']:dict(projection=digest(immutable_card_projection(c)),
                              assignment=digest(card_assignment_evidence(c)),lifecycle=lifecycle(c.get('lifecycle',INITIAL))) for c in cards}
    previous=state.get('version');baseline=state.get('catalog_baseline')
    if baseline is None and previous:
        # A version number/local subset cannot prove the previously adopted six-pack.
        if (previous!=version or not isinstance(state.get('checksums'),dict)
                or len(state['checksums'])!=6 or state['checksums']!=checksums):
            raise ValueError('缺少可信旧全目录基线：请核查并重新选择已保存摘要匹配的旧成功六包，再采集新版本；保留旧数据')
    elif baseline is not None:
        if (not isinstance(baseline,dict) or baseline.get('format')!=1
                or baseline.get('version')!=previous or not isinstance(baseline.get('cards'),dict)
                or not isinstance(baseline.get('checksums'),dict) or len(baseline['checksums'])!=6):
            raise ValueError('旧全目录基线损坏或版本不一致，保留旧数据并核查')
        if previous==version and baseline['checksums']!=checksums:
            raise ValueError('同一发布版本的不可变文件变化，保留旧数据')
        for sfc,old in baseline['cards'].items():
            if sfc not in fingerprints or fingerprints[sfc]['projection']!=old['projection']:
                raise PublicationError('card_conflict',CONFLICT+' (SFC '+sfc+' 全目录内容/归属变化或缺失)')
            if fingerprints[sfc]['assignment']!=old['assignment']:
                raise PublicationError('assignment_conflict',CONFLICT+' (SFC '+sfc+' 全目录分配证据变化)')
            compare_lifecycle(old.get('lifecycle',INITIAL),fingerprints[sfc]['lifecycle'])
    return dict(format=1,version=version,cards=fingerprints,checksums=checksums)

def _hours_index(con):
    index={}
    for row in con.execute('SELECT * FROM work_hours ORDER BY id'):
        key=(normalize_key(row['part_no']),normalize_key(row['part_name'] or ''),normalize_key(row['op_content'] or ''))
        index.setdefault(key,[]).append(dict(row))
    return index

def _candidates(con,card,op,index=None):
    # Derived keys never alter the shared card or the stored display text.
    rows=(index if index is not None else _hours_index(con)).get(
        (normalize_key(card['drawing_no']),normalize_key(card['material_name']),normalize_key(op['name'])),[])
    candidates=[]
    for row in rows:
        try: _validated_hours(row,row['work_type'])
        except ValueError: continue
        candidates.append(dict(row,sequence_match=normalize_key(str(row['op_no']))==str(op['seq']),
            candidate_digest=hashlib.sha256(dumps(row).encode('utf-8')).hexdigest()))
    return sorted(candidates,key=lambda r:(not r['sequence_match'],r['id']))

def _validated_hours(values,kind,*,save_to_ledger=False):
    if kind not in WORK_TYPES or not isinstance(values,dict): raise ValueError('请选择CNC/铣床/钻床及一组工时')
    result={}
    for key in ('prep_time','process_time','setup_time'):
        value=values.get(key,0)
        if isinstance(value,bool): raise ValueError('工时必须为非负有限数')
        try: number=float(value)
        except (ValueError,TypeError,OverflowError): raise ValueError('工时必须为非负有限数')
        if not math.isfinite(number):
            raise ValueError('工时必须为非负有限数')
        if save_to_ledger and key == 'process_time' and number <= 0:
            raise ValueError('存进台账的工序工时不能为 0')
        if number < 0:
            raise ValueError('工时必须为非负有限数')
        result[key]=number
    ppf=values.get('parts_per_fixture',1)
    if isinstance(ppf,bool): raise ValueError('一板几件必须为正整数')
    try: count=int(ppf)
    except (ValueError,TypeError,OverflowError): raise ValueError('一板几件必须为正整数')
    if count<1 or count!=ppf: raise ValueError('一板几件必须为正整数')
    result['parts_per_fixture']=count
    result['work_type']=kind
    return result

def _create_plan(con,card,op,values,source,ledger_id=None):
    saved=con.execute('SELECT management_state FROM card_import_operations WHERE card_op_id=?',(op['card_op_id'],)).fetchone()
    if saved and saved['management_state']!='current': raise ValueError('工序已人工完工或删除，须主动恢复后补工时')
    from backend.services.plan_state import source_lifecycle
    if source_lifecycle(con,op['card_op_id'])['status']!='active': raise ValueError('源卡已撤销，禁止新增计划')
    if con.execute('SELECT 1 FROM operations WHERE card_op_id=?',(op['card_op_id'],)).fetchone(): raise ValueError('工序已有叶子计划，不能重建父项')
    qty=int(_positive_quantity(card['quantity']))
    entry=con.execute('SELECT task_id FROM card_import_cards WHERE sfc=?',(card['sfc'],)).fetchone()
    task_id=entry['task_id']
    if task_id is None:
        task_id=con.execute('INSERT INTO tasks(task_no,drawing_no,part_name,quantity) VALUES (?,?,?,?)',
            (card['task_no'],card['drawing_no'],card['material_name'],qty)).lastrowid
        con.execute('UPDATE card_import_cards SET task_id=? WHERE sfc=?',(task_id,card['sfc']))
    total=values['prep_time']+math.ceil(qty/values['parts_per_fixture'])*(values['process_time']+values['setup_time'])
    if not math.isfinite(total): raise ValueError('总工时超出支持范围')
    item=str(uuid4())
    con.execute('''INSERT INTO operations(task_id,op_no,op_content,prep_time,process_time,setup_time,
        parts_per_fixture,total_time,quantity,sort_order,work_type,source_kind,card_op_id,plan_item_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,'card',?,?)''',
        (task_id,str(op['seq']),op['name'],values['prep_time'],values['process_time'],values['setup_time'],
         values['parts_per_fixture'],total,qty,op['seq'],values['work_type'],op['card_op_id'],item))
    con.execute("UPDATE card_import_operations SET status='imported',hours_source=?,hours_json=?,ledger_id=? WHERE card_op_id=?",
                (source,dumps(values),ledger_id,op['card_op_id']))
    if ledger_id is not None:
        original=con.execute('SELECT * FROM work_hours WHERE id=?',(ledger_id,)).fetchone()
        con.execute('INSERT OR IGNORE INTO config(key,value) VALUES (?,?)',
                    ('workhours_source:'+op['card_op_id'],dumps(dict(original))))
    return dict(card_op_id=op['card_op_id'],plan_item_id=item,status='imported',hours_source=source)

def list_card_imports(limit=50, offset=0, status=None, management='current', search=None) -> dict:
    limit=max(1,min(int(limit),100));offset=max(0,int(offset))
    if status and status not in ('pending_hours','ambiguous','imported','blocked_quantity'):raise ValueError('无效导入状态')
    if management not in ('current','all'):raise ValueError('无效管理筛选')
    search = (search or '').strip()
    with read_db() as con:
        con.execute('BEGIN')
        filters=['o.status=?'] if status else [];params=[status] if status else []
        if management=='current':
            filters.append("(EXISTS (SELECT 1 FROM operations p WHERE p.card_op_id=o.card_op_id AND p.lifecycle_state='current') OR (NOT EXISTS (SELECT 1 FROM operations p WHERE p.card_op_id=o.card_op_id) AND o.management_state='current'))")
        where='WHERE '+' AND '.join(filters) if filters else ''
        joined = ' FROM card_import_operations o JOIN card_import_cards c ON c.sfc=o.sfc '
        order = ' ORDER BY c.rowid,o.rowid'
        matching_ids = None
        if search:
            escaped = search.replace('\\', '\\\\').replace('%', r'\%').replace('_', r'\_')
            pattern = f'%{escaped}%'
            fields_match = r"(c.sfc LIKE ? ESCAPE '\' OR c.task_no LIKE ? ESCAPE '\' OR c.drawing_no LIKE ? ESCAPE '\')"
            candidates = con.execute(
                'SELECT o.card_op_id, o.sfc, c.card_json, ' + fields_match + ' AS fields_match' + joined + where + order,
                [pattern, pattern, pattern] + params)
            # The bundled SQLite has no JSON1. Decode each eligible card at most once.
            needle = search.casefold()
            matching_ids = []
            previous_sfc = None
            for candidate in candidates:
                if candidate['sfc'] != previous_sfc:
                    previous_sfc = candidate['sfc']
                    matches = candidate['fields_match'] or needle in (
                        json.loads(candidate['card_json']).get('material_name') or '').casefold()
                if matches:
                    matching_ids.append(candidate['card_op_id'])
            count = len(matching_ids)
        else:
            count = con.execute('SELECT COUNT(*) FROM card_import_operations o ' + where, params).fetchone()[0]
        offset = min(offset, ((count - 1) // limit) * limit) if count else 0
        if matching_ids is None:
            saved_rows = [dict(r) for r in con.execute(
                'SELECT o.*' + joined + where + order + ' LIMIT ? OFFSET ?', params + [limit, offset])]
        else:
            page_ids = matching_ids[offset:offset + limit]
            placeholders = ','.join('?' for _ in page_ids)
            saved_rows = [dict(r) for r in con.execute(
                'SELECT o.*' + joined + f'WHERE o.card_op_id IN ({placeholders})' + order, page_ids)] if page_ids else []
        sfcs=list({r['sfc'] for r in saved_rows});ids=[r['card_op_id'] for r in saved_rows]
        card_rows=con.execute('SELECT sfc,card_json FROM card_import_cards WHERE sfc IN ('+','.join('?' for _ in sfcs)+')',sfcs).fetchall() if sfcs else []
        plan_rows=con.execute('SELECT card_op_id,id,plan_item_id,quantity,work_type,lifecycle_state,lifecycle_revision FROM operations WHERE card_op_id IN ('+','.join('?' for _ in ids)+') ORDER BY id',ids).fetchall() if ids else []
        ledger_ids=list({r['ledger_id'] for r in saved_rows if r['ledger_id'] is not None})
        keys=['workhours_source:'+i for i in ids]+['workhours_archive:'+str(i) for i in ledger_ids]
        origins={r['key']:r['value'] for r in con.execute('SELECT key,value FROM config WHERE key IN ('+','.join('?' for _ in keys)+')',keys)} if keys else {}
        ledger={r['id']:dict(r) for r in con.execute('SELECT * FROM work_hours WHERE id IN ('+','.join('?' for _ in ledger_ids)+')',ledger_ids)} if ledger_ids else {}
        index=_hours_index(con) if any(r['status']!='imported' for r in saved_rows) else None
        raw=con.execute("SELECT value FROM config WHERE key='card_import_status'").fetchone()
    state=json.loads(raw[0]) if raw else dict(state='never_connected',version=None,error=None)
    cards={r['sfc']:json.loads(r['card_json']) for r in card_rows};plans={}
    for r in plan_rows:
        p=dict(r);plans.setdefault(p.pop('card_op_id'),[]).append(p)
    items=[]
    for saved in saved_rows:
            card=cards[saved['sfc']];op=json.loads(saved['operation_json'])
            item={key:card[key] for key in ('sfc','task_no','material_code','drawing_no','material_name','quantity')}
            item.update({key:op[key] for key in ('card_op_id','seq','procedure_code','name')})
            item.update(status=saved['status'],hours_source=saved['hours_source'],
                        management_state=saved['management_state'],management_revision=saved['management_revision'],source_lifecycle=card.get('lifecycle',dict(status='active',revision=1,changed_at=None)),
                        hours=json.loads(saved['hours_json']) if saved['hours_json'] else None,
                        ledger_id=saved['ledger_id'],publication_id=saved['publication_id'],generation=saved['generation'])
            item['candidates']=_candidates(None,card,op,index) if saved['status']!='imported' and saved['management_state']=='current' else []
            if saved['ledger_id'] is not None:
                origin=origins.get('workhours_source:'+op['card_op_id']);archive=origins.get('workhours_archive:'+str(saved['ledger_id']))
                item['ledger_source']=json.loads(origin) if origin else (json.loads(archive)['row'] if archive else ledger.get(saved['ledger_id']))
            item['plan_items']=plans.get(op['card_op_id'],[])
            items.append(item)
    return dict(state,items=items,total=count,limit=limit,offset=offset)

def _apply_to_waiting_ops(con, ledger_row, exclude_op_id):
    """Adopt the new ledger hours for eligible operations with the same name key."""
    source = _source(con)
    if 'drawing_conflicts' not in source:
        return 0
    drawing_conflicts = {tuple(pair) for pair in source['drawing_conflicts']}

    from backend.services.plan_state import source_lifecycle

    key = (normalize_key(ledger_row['part_no']), normalize_key(ledger_row['part_name'] or ''),
           normalize_key(ledger_row['op_content'] or ''))
    drawings = {}
    for row in con.execute('SELECT task_no,material_code,drawing_no FROM card_import_cards'):
        drawings.setdefault((row['task_no'], row['material_code']), set()).add(row['drawing_no'])
    waiting = con.execute('''SELECT o.card_op_id,o.operation_json,c.card_json,c.task_no,c.material_code
        FROM card_import_operations o JOIN card_import_cards c ON c.sfc=o.sfc
        WHERE o.status='pending_hours' AND o.management_state='current' AND o.card_op_id<>?''',
        (exclude_op_id,)).fetchall()
    index = _hours_index(con)
    applied = 0
    for saved in waiting:
        card = json.loads(saved['card_json'])
        op = json.loads(saved['operation_json'])
        if (normalize_key(card['drawing_no']), normalize_key(card['material_name']), normalize_key(op['name'])) != key:
            continue
        task_material = (saved['task_no'], saved['material_code'])
        if task_material in drawing_conflicts or len(drawings[task_material]) > 1:
            continue
        if source_lifecycle(con, saved['card_op_id'])['status'] != 'active':
            continue
        quantity = _positive_quantity(card['quantity'])
        if quantity != quantity.to_integral_value() or quantity > 9223372036854775807:
            continue
        candidates = _candidates(con, card, op, index)
        if len(candidates) != 1:
            continue
        chosen = candidates[0]  # _candidates has already excluded invalid hours.
        values = _validated_hours(chosen, chosen['work_type'])
        _create_plan(con, card, op, values, 'ledger', chosen['id'])
        applied += 1
    return applied


@serialized
def resolve_batch_hours(card_op_id: str, hours: dict, work_type: str, source: str,
                        save_to_ledger: bool = False) -> dict:
    """Adopt hours for one card operation, optionally saving them to the ledger."""
    with get_db() as con:
        con.execute('BEGIN IMMEDIATE')
        saved=con.execute('''SELECT o.*,c.card_json FROM card_import_operations o
            JOIN card_import_cards c ON c.sfc=o.sfc WHERE card_op_id=?''',(card_op_id,)).fetchone()
        if saved is None: raise ValueError('请先采集正式卡任务，未知卡工序')
        if saved['management_state']!='current' and not con.execute('SELECT 1 FROM operations WHERE card_op_id=?',(card_op_id,)).fetchone():
            raise ValueError('工序已人工完工或删除，须主动恢复后补工时')
        if saved['status']=='blocked_quantity': raise ValueError('排产仅支持范围内整数数量，不能截断')
        if save_to_ledger and source!='estimate':
            raise ValueError('只有填写本批工时时才能存入台账')
        not_saved = dict(saved_to_ledger=False, ledger_id=None, also_applied=0)
        if saved['status']=='imported':
            return dict(card_op_id=card_op_id,status='imported',already_imported=True,
                        hours_source=saved['hours_source'], **not_saved)
        if source not in ('ledger','estimate','manual'): raise ValueError('无效工时来源')
        card=json.loads(saved['card_json']);op=json.loads(saved['operation_json']);ledger_id=None
        if source=='ledger':
            ledger_id=hours.get('ledger_id') if isinstance(hours,dict) else None
            candidates=_candidates(con,card,op)
            chosen=next((c for c in candidates if type(ledger_id) is int and c['id']==ledger_id),None)
            if chosen is None or chosen['work_type']!=work_type:
                raise ValueError('候选已变化或类型不一致，请重新选择当前工时')
            if hours.get('candidate_digest') is not None and hours['candidate_digest']!=chosen['candidate_digest']:
                raise ValueError('候选已变化，请刷新并重新确认工时')
            hours=chosen
        if save_to_ledger and _candidates(con,card,op):
            raise ValueError('台账里已有这道工序，要改请到‘工时台账’页面')
        values=_validated_hours(hours, work_type, save_to_ledger=save_to_ledger)
        if not save_to_ledger:
            return dict(_create_plan(con,card,op,values,source,ledger_id), **not_saved)
        from backend.services.workhours_service import insert_ledger_row
        row = insert_ledger_row(
            con,
            dict(values, product_no='', part_no=card['drawing_no'], part_name=card.get('material_name') or '',
                 op_no=str(op['seq']), op_content=op['name']),
            {'page': 'plan', 'sfc': card['sfc'], 'card_op_id': card_op_id},
        )
        result = _create_plan(con, card, op, values, 'ledger', row['id'])
        also_applied = _apply_to_waiting_ops(con, row, card_op_id)
        return dict(result, saved_to_ledger=True, ledger_id=row['id'], also_applied=also_applied)

def import_card_tasks(publication_root: str) -> dict:
    from backend.services.automatic_tasks import manual
    result=manual(publication_root)
    if result is not None:return result
    return _collect_card_tasks(publication_root)

def _collect_card_tasks(publication_root: str) -> dict:
    from backend.database import activation_lock
    with activation_lock(), _IMPORT_LOCK:return _import_card_tasks(publication_root)

def _import_card_tasks(publication_root: str) -> dict:
    result=dict(imported=0,already_imported=0,pending_hours=0,ambiguous=0,errors=[])
    try:
        require_isolated_path(publication_root,get_config())
        cards,version,checksums,schema=_read_cards(publication_root)
        # Expensive immutable projection/baseline work consumes one local snapshot,
        # outside the business lock. The commit rechecks it before adopting anything.
        from backend.services.plan_publication import _revision
        with read_db() as con:
            con.execute('BEGIN');source=_source(con);revision=_revision(con)
            saved_cards=[dict(r) for r in con.execute('SELECT * FROM card_import_cards')]
            from backend.services.plan_recovery import setting,SOURCE_MEMORY
            control=setting(con,SOURCE_MEMORY)
        if schema<source.get('schema_version',1):raise ValueError('任务schema倒退，保留本地版本')
        baseline=_catalog_baseline(source,cards,version,checksums)
        check_source_control(dict(version=version,checksums=checksums,schema_version=schema,catalog_baseline=baseline),control)
        incoming={c['sfc']:c for c in cards}
        for saved in saved_cards:
            current=incoming.get(saved['sfc']);old=json.loads(saved['card_json'])
            if (current is None or immutable_card_projection(current)!=immutable_card_projection(old)
                    or card_assignment_evidence(current)!=card_assignment_evidence(old)):
                raise ValueError(CONFLICT+' (SFC '+saved['sfc']+')')
        drawings={}
        for card in cards:drawings.setdefault((card['task_no'],card['material_code']),set()).add(card['drawing_no'])
        drawing_conflicts = {pair for pair, numbers in drawings.items() if len(numbers) > 1}
        with get_db() as con:
            con.execute('BEGIN IMMEDIATE')
            if _revision(con)!=revision:raise ValueError('本地计划/工时在核对期间变化，请重试采集；保留当前修改')
            source=_source(con);previous=source['version']
            if previous and (previous['publisher_instance_id']!=version['publisher_instance_id'] or
                    version['generation']<previous['generation'] or
                    (version['generation']==previous['generation'] and version['publication_id']!=previous['publication_id'])):
                raise ValueError('任务来源变化或版本倒退，保留本地已采集版本')
            same_generation=bool(previous and previous['generation']==version['generation'])
            if same_generation and (previous!=version or (source.get('checksums') is not None and source['checksums']!=checksums)):
                raise ValueError('同一发布版本的不可变文件变化，保留本地已采集版本')
            for saved in saved_cards:
                current=incoming.get(saved['sfc'])
                if same_generation and source.get('checksums') is None and current!=json.loads(saved['card_json']):
                    raise ValueError('旧缓存同一发布版本的原文变化，保留本地已采集版本')
            if schema==2:
                # Adopt validated source state for existing cards even when plan import
                # is skipped. Keep archived body and baseline in the same transaction.
                for saved in saved_cards:
                    preserved=json.loads(saved['card_json'])
                    preserved['lifecycle']=lifecycle(incoming[saved['sfc']]['lifecycle'])
                    con.execute('UPDATE card_import_cards SET card_json=? WHERE sfc=?',(dumps(preserved),saved['sfc']))
            hours_index=None
            for card in cards:
                selected=[o for o in card['operations'] if o['unit_code']=='JJ']
                if not selected: continue
                if (card['task_no'],card['material_code']) in drawing_conflicts:
                    result['errors'].append(card['sfc']+': 同任务物料代码关联冲突图号，请核查，未新增计划')
                    # Existing adopted plans remain visible and unchanged.
                    for op in selected:
                        saved=con.execute('SELECT status FROM card_import_operations WHERE card_op_id=?',(op['card_op_id'],)).fetchone()
                        if saved and saved['status']=='imported': result['already_imported']+=1
                    continue
                archived=dict(card,lifecycle=lifecycle(card['lifecycle'])) if schema==2 else card
                con.execute('INSERT OR IGNORE INTO card_import_cards(sfc,card_json,task_no,material_code,drawing_no) VALUES (?,?,?,?,?)',
                    (card['sfc'],dumps(archived),card['task_no'],card['material_code'],card['drawing_no']))
                for op in selected:
                    saved=con.execute('SELECT * FROM card_import_operations WHERE card_op_id=?',(op['card_op_id'],)).fetchone()
                    if saved and saved['status']=='imported':
                        result['already_imported']+=1;continue
                    if saved and saved['management_state']!='current':
                        continue
                    from backend.services.plan_state import source_lifecycle
                    if (card.get('lifecycle',{}).get('status','active')!='active' or
                            saved and source_lifecycle(con,op['card_op_id'])['status']!='active'):
                        continue
                    con.execute('''INSERT OR IGNORE INTO card_import_operations
                        (card_op_id,sfc,operation_json,status,publication_id,generation) VALUES (?,?,?,'pending_hours',?,?)''',
                        (op['card_op_id'],card['sfc'],dumps(op),version['publication_id'],version['generation']))
                    if saved is None:saved=con.execute('SELECT * FROM card_import_operations WHERE card_op_id=?',(op['card_op_id'],)).fetchone()
                    qty=_positive_quantity(card['quantity'])
                    if qty!=qty.to_integral_value() or qty>9223372036854775807:
                        if saved['status']!='blocked_quantity':con.execute("UPDATE card_import_operations SET status='blocked_quantity' WHERE card_op_id=?",(op['card_op_id'],))
                        result['errors'].append(card['sfc']+': 排产仅支持范围内整数数量，不能截断');continue
                    if hours_index is None: hours_index=_hours_index(con)
                    candidates=_candidates(con,card,op,hours_index)
                    status='ambiguous' if len(candidates)>1 else 'pending_hours'
                    if len(candidates)==1:
                        wh=candidates[0]
                        try: values=_validated_hours(wh,wh['work_type'])
                        except ValueError as exc: result['errors'].append(card['sfc']+'/'+op['procedure_code']+': '+str(exc))
                        else:
                            _create_plan(con,card,op,values,'ledger',wh['id']);result['imported']+=1;continue
                    if saved['status']!=status:con.execute('UPDATE card_import_operations SET status=? WHERE card_op_id=?',(status,op['card_op_id']))
                    result[status]+=1
            state=dict(state='ok',schema_version=schema,version=version,checksums=checksums,catalog_baseline=baseline,error=None,code=None,message=None,details=dict(result),last_success_at=datetime.now(timezone(timedelta(hours=8))).isoformat())
            state['drawing_conflicts'] = sorted(drawing_conflicts)
            _save_source(con,state)
        return dict(result,state='ok',version=version)
    except (ValueError,OSError,TypeError,KeyError,sqlite3.Error) as exc:
        with get_db() as con:
            state=_source(con)
            state.update(state='unsupported' if isinstance(exc,PublicationError) and exc.code=='unsupported_version' else 'refresh_failed',error=str(exc),code=getattr(exc,'code','persistence_failed' if isinstance(exc,sqlite3.Error) else 'invalid_field'),message=str(exc),details=dict(unit_code='JJ'))
            _save_source(con,state)
        return dict(imported=0,already_imported=0,pending_hours=0,ambiguous=0,errors=[str(exc)],state=state['state'],version=state['version'],code=state['code'],message=state['message'],details=state['details'])
