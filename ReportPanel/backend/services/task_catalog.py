"""Login/manual-only collection of official cumulative CardParser tasks."""
import json
import hashlib
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation

from backend import auth, database
from backend.exchange_v1 import PublicationError, read_publication, normalize_key, make_card_op_id, validate_card_projection, immutable_card_projection, card_assignment_evidence
from backend.runtime_config import get_config, require_isolated_path
from backend.exchange_v2 import read_publication,card_projection,lifecycle,compare_lifecycle,INITIAL

UNITS = ('JJ','HGX','PQ','CG','ZL')
_LOCKS = {unit: threading.Lock() for unit in UNITS}
_queue_condition = threading.Condition()
_pending = {}
_running_unit = None
_queue_thread = None
_queue_stop = False
COLLECTION_LOCK = threading.RLock()
_SERVICE_COLLECTOR = object()


def _authorize_collection(session_id,unit,trigger):
    if session_id is _SERVICE_COLLECTOR and trigger=='automatic' and unit in UNITS:
        return
    auth.require_access(session_id,unit,action='refresh')


def queue_status():
    with _queue_condition:
        return dict(worker_count=int(bool(_queue_thread and _queue_thread.is_alive())),
                    queued_units=list(_pending), running_unit=_running_unit)


def enqueue_refresh(unit, session_id):
    """One worker, at most one pending check per unit; no periodic collection."""
    global _queue_thread, _queue_stop
    auth.require_access(session_id, unit, action='refresh')
    from backend.services.automatic_tasks import enqueue
    if enqueue():return dict(task_status(unit),queued=True,ok=True)
    with _queue_condition:
        _pending[unit] = session_id
        _queue_stop = False
        if _queue_thread is None or not _queue_thread.is_alive():
            _queue_thread = threading.Thread(target=_collection_worker, name='task-collection', daemon=True)
            _queue_thread.start()
        _queue_condition.notify_all()
    return dict(task_status(unit), queued=True, ok=True)


def _collection_worker():
    global _running_unit
    while True:
        with _queue_condition:
            while not _pending and not _queue_stop:
                _queue_condition.wait()
            if _queue_stop: return
            unit = next(iter(_pending))
            sid = _pending.pop(unit)
            _running_unit = unit
        try:
            refresh_unit_tasks(unit, 'login', sid)
        except Exception as exc:
            _queue_errors[unit] = str(exc)
            try:
                status = _task_status(unit)
                status.update(state='refresh_failed',error=str(exc),last_error=str(exc),last_failure_at=timestamp())
                with database.get_db('report') as conn: _save_status(conn, status)
            except Exception:
                # Keep a process-visible error even if the local status write failed.
                pass
        else:
            _queue_errors.pop(unit,None)
        finally:
            with _queue_condition:
                _running_unit = None
                _queue_condition.notify_all()


_queue_errors = {}


def wait_collection_idle(timeout=10):
    end = time.monotonic() + timeout
    with _queue_condition:
        while _pending or _running_unit:
            remaining = end-time.monotonic()
            if remaining <= 0: return False
            _queue_condition.wait(remaining)
    return True


def stop_collection():
    global _queue_stop, _queue_thread
    with _queue_condition:
        _queue_stop = True
        _pending.clear()
        _queue_condition.notify_all()
    if _queue_thread: _queue_thread.join(timeout=10)
    if _queue_thread and _queue_thread.is_alive(): raise RuntimeError('任务采集尚未停止')
    _queue_thread = None

def timestamp():
    from backend.protocol_time import protocol_time
    return protocol_time(datetime.now(timezone(timedelta(hours=8))).isoformat())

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
    return cards,version,pointer,checksums


def _task_status(unit_code):
    with database.get_db('report') as conn:
        row = conn.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit_code,)).fetchone()
    status = json.loads(row[0]) if row else dict(unit_code=unit_code, state='never_connected',
        version=None, generation=0, last_success_at=None, last_attempt_at=None, error=None,
        last_failure_at=None,last_error=None)
    with _queue_condition:
        status.update(check_pending=unit_code in _pending or _running_unit==unit_code,
                      cache_available=bool(status.get('version')), worker_error=_queue_errors.get(unit_code))
    return status


def _public_status(status):
    return {k:v for k,v in status.items() if k not in ('checksums','catalog_baseline')}


def task_status(unit_code):
    return _public_status(_task_status(unit_code))


def _save_status(conn, status):
    conn.execute('INSERT OR REPLACE INTO task_sources(unit_code,status_json) VALUES (?,?)',
                 (status['unit_code'],json.dumps(status,ensure_ascii=False)))


def _catalog_baseline(state,cards,version,checksums):
    """Full directory memory belongs to this unit's successful adoption only."""
    def digest(value):
        raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()
    fingerprints={c['sfc']:dict(projection=digest(immutable_card_projection(c)),
                              assignment=digest(card_assignment_evidence(c)),lifecycle=lifecycle(c.get('lifecycle',INITIAL))) for c in cards}
    previous=state.get('version');baseline=state.get('catalog_baseline')
    if baseline is None and previous:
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
                raise PublicationError('card_conflict','已采集卡内容/归属变化或累计卡缺失，须核查 (SFC '+sfc+')')
            if fingerprints[sfc]['assignment']!=old['assignment']:
                raise PublicationError('assignment_conflict','已采集卡分配证据变化，须核查 (SFC '+sfc+')')
            compare_lifecycle(old.get('lifecycle',INITIAL),fingerprints[sfc]['lifecycle'])
    return dict(format=1,version=version,cards=fingerprints,checksums=checksums)


def refresh_unit_tasks(unit_code: str, trigger: str, session_id: str) -> dict:
    auth.require_access(session_id, unit_code, action='refresh')
    if trigger not in ('login','manual') or unit_code not in UNITS:
        raise ValueError('只允许登录检查或手动采集')
    from backend.services.automatic_tasks import manual
    result=manual(unit_code)
    if result is not None:return result
    with COLLECTION_LOCK:
        return _refresh_unit_tasks(unit_code,trigger,session_id)


def _refresh_unit_tasks(unit_code,trigger,session_id,_package=None):
    _authorize_collection(session_id,unit_code,trigger)
    # Serial read+validate+commit: a slow reader cannot commit after a newer reader.
    with _LOCKS[unit_code]:
        with database.BUSINESS_LOCK:
            epoch=database.DATA_EPOCH
            status = _task_status(unit_code)
            with database.get_db('report') as conn:
                saved=conn.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit_code,)).fetchone()
                captured_state=saved[0] if saved else None
        status.update(last_attempt_at=timestamp(),trigger=trigger)
        try:
            root = database.get_setting('task_publication_root') or get_config()['share_root']
            require_isolated_path(root,get_config())
            cards, version, pointer, checksums = _package if _package is not None else _read_cards(root)
            # One document per card is read/compared once, outside the submit gate.
            from contextlib import closing
            from backend.services.publication import readonly
            with database.SNAPSHOT_LOCK, closing(readonly(database.REPORT_DB_PATH)) as view:
                with database.BUSINESS_LOCK:
                    view.execute('BEGIN')
                    saved_state=view.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit_code,)).fetchone()
                old_state=saved_state[0] if saved_state else None
                if database.DATA_EPOCH!=epoch or old_state!=captured_state:
                    raise ValueError('本地数据在采集期间变化，保留当前数据并重新采集')
                existing={r['card_op_id']:dict(r) for r in view.execute("SELECT card_op_id,source_card_id FROM op_mapping WHERE source_kind='card' AND unit_code=?",(unit_code,))}
                archived_ids={r[0] for r in view.execute('SELECT card_id FROM source_cards')}
                documents=[r[0] for r in view.execute('''SELECT c.body_json FROM source_cards c WHERE EXISTS
                    (SELECT 1 FROM op_mapping m WHERE m.source_card_id=c.card_id AND m.unit_code=? AND m.source_kind='card')''',(unit_code,))]
            previous=status['version']
            if pointer['schema_version']<status.get('schema_version',1):raise ValueError('任务schema倒退，保留有效缓存')
            if previous and (previous['publisher_instance_id']!=version['publisher_instance_id']
                    or version['generation']<previous['generation']
                    or (version['generation']==previous['generation'] and version['publication_id']!=previous['publication_id'])):
                raise ValueError('任务来源变化或版本倒退，保留有效缓存')
            same_generation=bool(previous and previous['generation']==version['generation'])
            if same_generation and (previous!=version or (status.get('checksums') is not None and status['checksums']!=checksums)):
                raise ValueError('同一发布版本的不可变文件变化，保留有效缓存')
            unchanged=previous==version
            incoming_cards={c['sfc']:c for c in cards}
            for raw in documents:
                old_card=json.loads(raw);candidate=incoming_cards.get(old_card['sfc'])
                if same_generation and status.get('checksums') is None and candidate!=old_card:
                    raise ValueError('旧缓存同一发布版本的原文变化，保留有效缓存')
                if candidate is None or immutable_card_projection(candidate)!=immutable_card_projection(old_card):
                    raise PublicationError('card_conflict','已采集卡内容/归属/分配证据变化，须核查')
                if card_assignment_evidence(candidate)!=card_assignment_evidence(old_card):
                    raise PublicationError('assignment_conflict','已采集卡分配证据变化，须核查')
            baseline=_catalog_baseline(status,cards,version,checksums)
            incoming={};raw_cards={}
            if not unchanged:
                for card in cards:
                    local_ops=[o for o in card['operations'] if o['unit_code']==unit_code]
                    if not local_ops:continue
                    qty=_positive_quantity(card['quantity'])
                    for op in local_ops:incoming[op['card_op_id']]=(card,op,qty)
                    if pointer['schema_version']==2 or any(o['card_op_id'] not in existing for o in local_ops):
                        raw_cards[card['sfc']]=json.dumps(card,ensure_ascii=False,sort_keys=True)
                if not set(existing).issubset(incoming):
                    raise ValueError('累计任务缺少已采集工序，保留缓存')
            card_ids={sfc:hashlib.sha256(raw.encode('utf-8')).hexdigest() for sfc,raw in raw_cards.items()}
            new_documents=[(card_ids[sfc],sfc,raw) for sfc,raw in raw_cards.items() if card_ids[sfc] not in archived_ids]
            with database.get_db('report') as conn:
                conn.execute('BEGIN IMMEDIATE')
                _authorize_collection(session_id,unit_code,trigger)
                current=conn.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit_code,)).fetchone()
                if database.DATA_EPOCH!=epoch or (current[0] if current else None)!=old_state:
                    raise ValueError('本地数据在采集期间变化，保留当前数据并重新采集')
                if not unchanged:
                    conn.executemany('INSERT OR IGNORE INTO source_cards(card_id,sfc,body_json) VALUES (?,?,?)',new_documents)
                    for oid,(card,op,qty) in incoming.items():
                        if oid in existing:
                            if pointer['schema_version']==2:
                                conn.execute('UPDATE op_mapping SET source_card_id=? WHERE card_op_id=?',(card_ids[card['sfc']],oid))
                            continue
                        collision=conn.execute("SELECT * FROM op_mapping WHERE source_kind='card' AND production_order_code=? AND working_procedure_code=?",
                                              (card['sfc'],op['procedure_code'])).fetchone()
                        if collision: raise ValueError('与历史/其他单位身份冲突，须核查')
                        for legacy in conn.execute("SELECT * FROM op_mapping WHERE source_kind='legacy' AND production_order_code=? AND working_procedure_code=?", (card['sfc'],op['procedure_code'])).fetchall():
                            conn.execute('INSERT OR IGNORE INTO mapping_quarantine VALUES (?,?,?,?,?)',
                                (legacy['id'],json.dumps(dict(legacy),ensure_ascii=False,sort_keys=True),oid,timestamp(),'旧联调映射保留在历史命名空间，不参与正式登记'))
                        integer=int(qty) if qty==qty.to_integral_value() and qty<=9223372036854775807 else None
                        conn.execute('''INSERT INTO op_mapping(production_order_code,working_procedure_code,
                            kind,task_no,drawing_no,part_name,op_no,op_name,qty,verified,
                            source_kind,card_op_id,unit_code,quantity_text,source_card_id,material_code)
                            VALUES (?,?,'card',?,?,?,?,?,?,0,'card',?,?,?,?,?)''',
                            (card['sfc'],op['procedure_code'],card['task_no'],card['drawing_no'],card['material_name'],
                             str(op['seq']),op['name'],integer,oid,unit_code,card['quantity'],
                             card_ids[card['sfc']],card['material_code']))
                adopted=dict(status,schema_version=pointer['schema_version'])
                adopted.update(state='ok',version=version,generation=version['generation'],
                              last_success_at=timestamp(),error=None,code=None,message=None,details={},unchanged=unchanged,
                              pointer=pointer,checksums=checksums,catalog_baseline=baseline)
                _save_status(conn,adopted)
                from backend.services.coverage import reconcile
                coverage_changed=reconcile(conn,unit_code,'task_collection:'+version['publication_id'],collect=True)
                if not unchanged or coverage_changed: database.mark_publication(conn, unit_code)
            status=adopted  # never advance failure status from an uncommitted transaction
            if not unchanged or coverage_changed:
                from backend.services.publication import request_publication
                request_publication(unit_code)
            return dict(_public_status(status),ok=True)
        except auth.AccessDenied:
            raise
        except (ValueError, OSError, TypeError, KeyError, sqlite3.Error) as exc:
            with database.get_db('report') as conn:
                current=conn.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit_code,)).fetchone()
                if database.DATA_EPOCH!=epoch or (current[0] if current else None)!=captured_state:
                    # Old work cannot overwrite a restored/adopted version, even on failure.
                    status=_task_status(unit_code)
                    return dict(_public_status(status),ok=False,state='refresh_failed',
                        error='本地数据已变化，原采集失败结果未写入；请重新采集: '+str(exc))
                status.update(state='unsupported' if isinstance(exc,PublicationError) and exc.code=='unsupported_version' else 'refresh_failed',
                              error=str(exc),last_failure_at=timestamp(),last_error=str(exc),code=getattr(exc,'code','persistence_failed' if isinstance(exc,sqlite3.Error) else 'invalid_field'),message=str(exc),details=dict(unit_code=unit_code))
                _save_status(conn,status)
            return dict(_public_status(status),ok=False)


def source_lifecycle(mapping, conn=None):
    """Source status is independent of mapping authorization. V1 defaults active."""
    if mapping['source_kind'] != 'card':
        return 'active'
    if conn is None:
        with database.get_db('report') as view:
            return source_lifecycle(mapping, view)
    raw = mapping['source_card_json']
    if mapping['source_card_id']:
        doc = conn.execute('SELECT body_json FROM source_cards WHERE card_id=?',
                           (mapping['source_card_id'],)).fetchone()
        raw = doc[0] if doc else None
    if not raw:
        raise ValueError('缺少本地源卡证据，请核查')
    card = json.loads(raw)
    lifecycle = card.get('lifecycle', dict(status='active', revision=1, changed_at=None))
    if not isinstance(lifecycle, dict) or lifecycle.get('status') not in ('active','revoked'):
        raise ValueError('源卡状态无效，请核查')
    return lifecycle['status']


def resolve_scan(payload: str, session_id: str) -> dict:
    session = auth.require_access(session_id)
    try:
        data=json.loads(payload)
        sfc=normalize_key(data['productionOrderCode'])
        code=normalize_key(data['workingProcedureCode'])
        if not sfc or not code: raise ValueError('empty')
    except (ValueError, TypeError, KeyError):
        return dict(ok=False,code='INVALID',message='无效二维码')
    with database.get_db('report') as conn:
        rows=conn.execute("SELECT * FROM op_mapping WHERE source_kind='card' AND active=1 AND production_order_code=? AND working_procedure_code=?",(sfc,code)).fetchall()
    if len(rows)!=1:
        return dict(ok=False,code='UNMAPPED',message='没有唯一有效卡任务，请联系管理员采集',detail=dict(raw=payload))
    mapping=dict(rows[0])
    auth.require_access(session_id,mapping['unit_code'],session['mode'],session['team_id'],'scan')
    try:
        if source_lifecycle(mapping)=='revoked':
            return dict(ok=False,code='SOURCE_REVOKED',message='源卡已撤销，禁止新增；历史登记可由授权人员更正')
    except (ValueError, TypeError, KeyError) as exc:
        return dict(ok=False,code='CARD_INVALID',message=str(exc))
    if mapping['qty'] is None:
        return dict(ok=False,code='QUANTITY_REVIEW',message='当前登记仅支持范围内整数卡数量，不能截断，请核查')
    return dict(ok=True,mapping=mapping)

