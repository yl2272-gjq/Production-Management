"""JJ cumulative whitelist SQLite export with a final atomic version pointer."""
import hashlib
import errno
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from backend.database import get_db, read_db, get_db_path, activation_lock
from backend.runtime_config import get_config, require_isolated_path
from backend.exchange_v1 import read_publication, _safe_file, _json_file, _read_publication_once
from backend.protocol_time import protocol_time
from backend.capacity_contract import KEY as CAPACITY_KEY, capacity_item
from backend.calendar_contract import KEY as CALENDAR_KEY, build as build_calendar, enabled as calendar_enabled

from backend.services.mirror_store import is_file_in_use

_POINTER_UNSET=object()
POINTER_REPLACE_DELAYS=(0.05,0.1,0.2,0.4,0.8,1.0)

POINTER='计划/JJ/current.json'
_PUBLISH_LOCK=threading.Lock()
_stop=threading.Event()
_wake=threading.Event()
_active=threading.Event()
_worker_lock=threading.Lock()
_worker_thread=None
_worker_error=None
_auto_guard_blocked=threading.Event()
DEBOUNCE_SECONDS=5
MIN_PUBLISH_INTERVAL=60
_attempt_context=threading.local()
_guard_error=None
GUARD_KEY="plan_auto_publication_guard"


class PublishGuardError(ValueError):
    """Publishing would overwrite protected source, revision or recovery evidence."""


class _PublicationStopped(Exception):
    pass

@contextmanager
def _publication_lock(stop_event=None):
    # Independent publication mutex; never acquired while holding get_db().
    if stop_event is None:
        _PUBLISH_LOCK.acquire()
    else:
        while not _PUBLISH_LOCK.acquire(timeout=.1):
            if stop_event.is_set():raise _PublicationStopped()
        if stop_event.is_set():
            _PUBLISH_LOCK.release();raise _PublicationStopped()
    try:
        path=Path(get_db_path()+'.plan-publish.lock');path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('a+b') as stream:
            stream.seek(0);stream.write(b'0');stream.flush();stream.seek(0)
            if os.name=='nt':
                import msvcrt
                def acquire():msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK if stop_event is not None else msvcrt.LK_LOCK,1)
            else:
                import fcntl
                def acquire():fcntl.flock(stream.fileno(),fcntl.LOCK_EX | (fcntl.LOCK_NB if stop_event is not None else 0))
            while True:
                try:acquire();break
                except OSError as exc:
                    if stop_event is None or exc.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):raise
                    if stop_event.wait(.1):raise _PublicationStopped()
            try:yield
            finally:
                stream.seek(0)
                if os.name=='nt':msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
                else:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)
    finally:_PUBLISH_LOCK.release()

def _revision(db,for_plan=False):
    row=db.execute('SELECT epoch,'+('plan_revision' if for_plan else 'revision')+' FROM query_revision WHERE singleton=1').fetchone()
    if row is None:raise ValueError('本地查询修订缺失，请核查数据库')
    return list(row)
DDL='''
CREATE TABLE PlanRow (
 plan_item_id TEXT PRIMARY KEY,card_op_id TEXT,source_kind TEXT NOT NULL CHECK(source_kind IN ('card','legacy')),
 quantity TEXT NOT NULL,work_type TEXT,machine_id TEXT,machine_name TEXT,start_at TEXT,end_at TEXT,
 state TEXT NOT NULL,frozen INTEGER NOT NULL CHECK(frozen IN (0,1)),hours_source TEXT,
 task_publication_id TEXT,task_generation INTEGER,
 CHECK ((source_kind='legacy' AND card_op_id IS NULL) OR (source_kind='card' AND card_op_id IS NOT NULL)));
CREATE TABLE Coverage (
 source_kind TEXT NOT NULL,unit_code TEXT NOT NULL,channel TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('ok','never_connected','refresh_failed','unsupported')),
 last_success_publication_id TEXT,last_success_at TEXT,covered_card_op_ids_json TEXT NOT NULL,
 available INTEGER NOT NULL CHECK(available IN (0,1)),PRIMARY KEY(source_kind,unit_code,channel));
CREATE TABLE PackageMeta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
'''
DDL_V2=DDL.replace('task_publication_id TEXT,task_generation INTEGER,', '''task_publication_id TEXT,task_generation INTEGER,
 lifecycle_revision INTEGER NOT NULL,last_planned_machine_id TEXT,last_planned_machine_name TEXT,
 last_planned_start_at TEXT,last_planned_end_at TEXT,''')+'''
CREATE TABLE PlanOperationState(card_op_id TEXT PRIMARY KEY,management_state TEXT NOT NULL,
 revision INTEGER NOT NULL,task_publication_id TEXT NOT NULL,task_generation INTEGER NOT NULL);
'''


def read_plan_publication(root, pointer=POINTER):
    """Producer-only reading of its own V1/V2 plan; public catalog reader stays V1."""
    schema=_json_file(root,pointer).get('schema_version')
    if type(schema) is not int or schema not in (1,2): raise ValueError('不支持的计划版本')
    return _read_publication_once(root,pointer,schema)


def _history_when_pointer_missing(root,state):
    """A missing pointer must not reset a known publisher's generation."""
    from backend.exchange_v1 import _manifest
    # scandir propagates missing/unreachable share errors instead of recreating it.
    with os.scandir(str(root)):pass
    folder=root/'计划/JJ/versions';packages=[]
    if folder.exists():
        with os.scandir(str(folder)) as entries:
            names=sorted(e.name for e in entries if e.name.endswith('.manifest.json'))
        for name in names:
            relative='计划/JJ/versions/'+name
            schema=_json_file(str(root),relative).get('schema_version')
            if type(schema) is not int or schema not in (1,2):raise ValueError('历史计划schema不支持')
            manifest,files=_manifest(str(root),relative,schema)
            if manifest['publisher']!='PlanningPanel' or manifest['publisher_instance_id']!=get_config()['publisher_instance_id']:raise PublishGuardError('历史计划来源不同，禁止猜测代次')
            packages.append(dict(manifest=manifest,files=files))
    if not packages:
        if state.get('generation',0):raise PublishGuardError('计划指针和已验证历史均缺失，须人工核查')
        return None
    generations={}
    for p in packages:
        m=p['manifest'];g=m['generation']
        if g in generations and generations[g]!=m['publication_id']:raise PublishGuardError('历史计划同代次冲突')
        generations[g]=m['publication_id']
    return max(packages,key=lambda p:p['manifest']['generation'])


def dumps(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def _timestamp(value):
    if value is None:return None
    dt=datetime.fromisoformat(value)
    return protocol_time((dt.replace(tzinfo=timezone(timedelta(hours=8))) if dt.tzinfo is None else dt).isoformat())


def _capture(db):
    revision=_revision(db,for_plan=True)
    rows=[dict(r) for r in db.execute('''SELECT o.*,t.task_no,COALESCE(o.quantity,t.quantity) AS plan_quantity,
        c.hours_source,c.publication_id,c.generation,h.value AS origin FROM operations o JOIN tasks t ON t.id=o.task_id
        LEFT JOIN card_import_operations c ON c.card_op_id=o.card_op_id
        LEFT JOIN config h ON h.key='plan_hours:'||o.plan_item_id ORDER BY o.plan_item_id''')]
    covered=[r[0] for r in db.execute('SELECT card_op_id FROM card_import_operations ORDER BY card_op_id')]
    saved=db.execute("SELECT value FROM config WHERE key='card_import_source'").fetchone()
    operation_states=[dict(card_op_id=r['card_op_id'],management_state=r['management_state'],revision=r['management_revision'],
        task_publication_id=r['publication_id'],task_generation=r['generation']) for r in db.execute('SELECT * FROM card_import_operations ORDER BY card_op_id')]
    cards={r['sfc']:json.loads(r['card_json']) for r in db.execute('SELECT sfc,card_json FROM card_import_cards')}
    expected={r['card_op_id']:cards[r['sfc']]['quantity'] for r in db.execute("SELECT card_op_id,sfc FROM card_import_operations WHERE status='imported'")}
    rest_days=[(r[0],r[1]) for r in db.execute('SELECT date,label FROM rest_days ORDER BY date')]
    return rows,covered,saved[0] if saved else None,revision,operation_states,expected,rest_days

def _snapshot(captured):
    rows,covered,saved,revision,operation_states,expected=captured[:6]
    totals={}
    for row in rows:
        if row['source_kind']=='card': totals[row['card_op_id']]=totals.get(row['card_op_id'],Decimal(0))+Decimal(str(row['plan_quantity']))
    if set(totals)!=set(expected) or any(totals[key]!=Decimal(value) for key,value in expected.items()):
        raise ValueError('卡计划全部状态的叶子数量不守恒，拒绝发布，请核查拆分历史')
    from backend.services.plan_state import plan_capability
    schema=2 if plan_capability()['enabled'] else 1
    items=[]
    for row in rows:
        qty=Decimal(str(row['plan_quantity']))
        if not qty.is_finite() or qty<0:raise ValueError('计划数量无效，拒绝发布')
        quantity=format(qty,'f')
        if '.' in quantity:quantity=quantity.rstrip('0').rstrip('.')
        source=row['hours_source'] if row['source_kind']=='card' else 'legacy'
        if row['origin']:source=json.loads(row['origin'])['source']
        if row['source_kind']=='card' and not row['publication_id']:raise ValueError('卡计划缺少持久导入登记')
        state=row['lifecycle_state'] if row['lifecycle_state']!='current' else 'hold' if row['plan_status']=='hold' else ('assigned' if row['machine_no'] and row['start_time'] and row['end_time'] else 'pending')
        if schema==1 and state in ('completed','deleted'):raise PublishGuardError('计划含生命周期状态，禁止伪装或降级发布旧版本')
        items.append(dict(plan_item_id=row['plan_item_id'],card_op_id=row['card_op_id'],source_kind=row['source_kind'],
            quantity=quantity,work_type=row['work_type'],machine_id=row['machine_no'],machine_name=row['machine_no'],
            start_at=_timestamp(row['start_time']),end_at=_timestamp(row['end_time']),state=state,
            frozen=int(bool(row['frozen'])),hours_source=source,task_publication_id=row['publication_id'],task_generation=row['generation']))
        if schema==2:
            history=json.loads(row['last_plan_snapshot_json']) if row['last_plan_snapshot_json'] else {}
            items[-1].update(lifecycle_revision=row['lifecycle_revision'],last_planned_machine_id=history.get('machine_no'),
                last_planned_machine_name=history.get('machine_no'),last_planned_start_at=_timestamp(history.get('start_time')),
                last_planned_end_at=_timestamp(history.get('end_time')))
    task_version=json.loads(saved).get('version') if saved else None
    result=dict(items=items,covered=covered,task_version=task_version)
    result[CAPACITY_KEY]=dict(version=1,daily_hours=21,items=[capacity_item(
        row['plan_item_id'],row['parts_per_fixture'],row['process_time'],row['setup_time']) for row in rows])
    if calendar_enabled():
        result[CALENDAR_KEY]=build_calendar(captured[6] if len(captured)>6 else [])
    if schema==2:
        result.update(schema_version=2,operation_states=operation_states)
        inverted=[]
        from backend.protocol_time import parse_time
        for row,item in zip(rows,items):
            arrangements=[]
            for label,machine,start,end in (
                    ('当前安排',item['machine_id'],item['start_at'],item['end_at']),
                    ('历史安排',item['last_planned_machine_id'],item['last_planned_start_at'],item['last_planned_end_at'])):
                if start and end and parse_time(end)<=parse_time(start):
                    arrangements.append('设备 %s，开始 %s，结束 %s（%s）'%(machine or '未指定',start,end,label))
            if arrangements:inverted.append('任务号 %s，工序 %s：%s'%(row['task_no'],row['op_no'],'；'.join(arrangements)))
        if inverted:
            suffix='；等共 %s 条'%len(inverted) if len(inverted)>5 else ''
            raise ValueError('计划时间倒挂，发布会失败：'+'；'.join(inverted[:5])+suffix)
        from backend.services.plan_validation import validate_v2_snapshot
        validate_v2_snapshot(result)
    elif any(r['management_state']!='current' for r in operation_states):raise PublishGuardError('工序含抑制状态，禁止降级发布旧版本')
    return result


def _state(db):
    row=db.execute("SELECT value FROM config WHERE key='plan_publication'").fetchone()
    return json.loads(row[0]) if row else dict(shared_state='pending',generation=0,publication_id=None)


def _public_state(state):
    result={k:v for k,v in state.items() if k not in ('snapshot','input_revision')}
    if result.get('recovery'):
        result['recovery']={k:result['recovery'][k] for k in ('request_id','audit_ref','safety_backup')}
    return result


def _extensions(snapshot):
    return [CALENDAR_KEY] if snapshot and CALENDAR_KEY in snapshot else []


def _save(state, connection=None):
    raw=dumps(state);metadata=dumps(dict(_public_state(state),input_revision=state.get('input_revision'),
                                      extensions=_extensions(state.get('snapshot'))))
    with (nullcontext(connection) if connection is not None else get_db()) as db:
        if state.get('input_revision') and state['input_revision'][0]!=_revision(db)[0]:
            raise PublishGuardError('本地数据库在发布期间恢复/切换，保留恢复状态，请重新核查发布')
        current=_state(db)
        if current.get('generation',0)>state.get('generation',0):raise PublishGuardError('本地已有更新的发布状态，保留更新结果')
        db.execute("INSERT OR REPLACE INTO config(key,value) VALUES ('plan_publication',?)",(raw,))
        db.execute("INSERT OR REPLACE INTO config(key,value) VALUES ('plan_publication_status',?)",(metadata,))
        if state.get('schema_version')==2:
            db.execute("INSERT OR REPLACE INTO config VALUES ('plan_schema_high_water','2')")
        if state['shared_state']=='published':
            review_id=(state.get('recovery') or {}).get('review_id')
            if review_id:
                from backend.services.plan_recovery import clear_review
                clear_review(db,review_id)
            from backend.services.plan_recovery import setting, memory_merge, MEMORY
            memory=memory_merge(setting(db,MEMORY),state['snapshot'],state['generation'],state['publisher_instance_id'])
            db.execute('INSERT OR REPLACE INTO config VALUES (?,?)',(MEMORY,dumps(memory)))
            if state.get('input_revision')==_revision(db,for_plan=True):
                db.execute("DELETE FROM config WHERE key='plan_lifecycle_publication_requested'")
            db.execute("INSERT OR REPLACE INTO config VALUES ('plan_retention_requested','1')")
            db.execute("INSERT OR REPLACE INTO config VALUES ('plan_retention_due_at','0')")
        if state.get('recovery'):
            from backend.services.plan_recovery import setting, RECEIPT
            key=RECEIPT+state['recovery']['request_id'];receipt=setting(db,key)
            if receipt:
                from backend.services.plan_state import plan_capability
                receipt['result']=dict(_public_state(state),local_state='saved',extensions=_extensions(state.get('snapshot')),
                    auto_publish_in_progress=_active.is_set(),
                    recovery_review_active=_review_active(db),
                    auto_publish_paused_reason=state.get('error') if state.get('publish_guard') else None,
                    pending=state['shared_state']!='published' or state.get('input_revision')!=_revision(db,for_plan=True)
                        or _extensions(state.get('snapshot'))!=([CALENDAR_KEY] if calendar_enabled() else []),capability=plan_capability())
                if receipt['result']['pending'] and state['shared_state']=='published':
                    receipt['result']['shared_state']='pending'
                db.execute('INSERT OR REPLACE INTO config VALUES (?,?)',(key,dumps(receipt)))


def publication_status():
    with read_db() as db:
        db.execute('BEGIN')
        row=db.execute("SELECT value FROM config WHERE key='plan_publication_status'").fetchone()
        state=json.loads(row[0]) if row else dict(shared_state='pending',generation=0,publication_id=None)
        changed=state.get('input_revision')!=_revision(db,for_plan=True)
        wanted=[CALENDAR_KEY] if calendar_enabled() else []
        published_extensions=state.get('extensions',[])
        if state.get('shared_state')=='published' and 'extensions' not in state:
            # W4 could publish a calendar before compact status recorded extensions.
            published_extensions=_extensions(_state(db).get('snapshot'))
        changed=changed or (state.get('shared_state')=='published' and published_extensions!=wanted)
        guard=_guard_status(db)
        review=_review_active(db)
    result={k:v for k,v in state.items() if k not in ('snapshot','input_revision')}
    result['local_state']='saved'
    result['pending']=changed or state['shared_state']!='published'
    result['auto_publish_in_progress']=_active.is_set()
    result['recovery_review_active']=review
    if guard or _auto_guard_blocked.is_set():
        result['publish_guard']=True
        result['error']=_guard_error or (guard or {}).get('error') or result.get('error')
    result['auto_publish_paused_reason']=result.get('error') if result.get('publish_guard') else None
    if _worker_error and result['pending'] and not result.get('error'):result['error']=_worker_error
    from backend.services.plan_state import plan_capability
    result['capability']=plan_capability()
    if changed and state['shared_state']=='published':result['shared_state']='pending'
    return result


def _immutable(root,name,raw):
    path=Path(_safe_file(str(root),name));path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        if path.read_bytes()!=raw:raise PublishGuardError('不可变版本文件已存在且内容不同')
        return
    temporary=path.with_name('.'+path.name+'-'+uuid4().hex+'.tmp')
    try:
        with temporary.open('xb') as stream:
            stream.write(raw);stream.flush();os.fsync(stream.fileno())
        os.rename(str(temporary),str(path))
    finally:
        if temporary.exists():temporary.unlink()


def _replace_pointer(root,raw,original_pointer=_POINTER_UNSET):
    path=Path(_safe_file(str(root),POINTER));path.parent.mkdir(parents=True,exist_ok=True)
    if original_pointer is _POINTER_UNSET:
        context=getattr(_attempt_context,'value',None)
        original_pointer=context['original_pointer'] if context and 'original_pointer' in context else (path.read_bytes() if path.exists() else None)
    temporary=path.with_name('.current-'+uuid4().hex+'.tmp')
    try:
        with temporary.open('xb') as stream:
            stream.write(raw);stream.flush();os.fsync(stream.fileno())
        retries=0
        while True:
            try:
                os.replace(str(temporary),str(path))
                break
            except OSError as exc:
                if not is_file_in_use(exc):raise
                if retries==len(POINTER_REPLACE_DELAYS):
                    try:written=path.read_bytes()
                    except OSError:raise exc
                    if written==raw:break
                    raise
                time.sleep(POINTER_REPLACE_DELAYS[retries])
                current = path.read_bytes() if path.exists() else None
                if current == raw:
                    break
                if current != original_pointer:
                    raise PublishGuardError('共享计划指针在发布期间改变，保留新指针并人工核查')
                retries+=1
        if retries:logging.getLogger(__name__).info('计划指针被占用，重试 %s 次后成功',retries)
        return retries
    finally:
        if temporary.exists():temporary.unlink()


def _sqlite_snapshot(snapshot,state,path):
    with closing(sqlite3.connect(str(path))) as db:
        schema=snapshot.get('schema_version',1)
        db.executescript(DDL_V2 if schema==2 else DDL)
        for item in snapshot['items']:
            keys=list(item)
            db.execute('INSERT INTO PlanRow('+','.join(keys)+') VALUES ('+','.join('?' for _ in keys)+')',tuple(item.values()))
        db.execute('INSERT INTO Coverage VALUES (?,?,?,?,?,?,?,?)',
            ('plan','JJ','plan','ok',state['publication_id'],state['published_at'],dumps(snapshot['covered']),1))
        if schema==2:
            for row in snapshot['operation_states']:
                db.execute('INSERT INTO PlanOperationState VALUES (?,?,?,?,?)',tuple(row[k] for k in ('card_op_id','management_state','revision','task_publication_id','task_generation')))
        metadata=dict(schema_version=schema,unit_code='JJ',task_version=snapshot['task_version'])
        if CAPACITY_KEY in snapshot:metadata[CAPACITY_KEY]=snapshot[CAPACITY_KEY]
        if CALENDAR_KEY in snapshot:metadata[CALENDAR_KEY]=snapshot[CALENDAR_KEY]
        for key,value in metadata.items():
            db.execute('INSERT INTO PackageMeta VALUES (?,?)',(key,dumps(value)))
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('计划交换库校验失败')


def _review_active(db):
    from backend.services.plan_recovery import active_review
    return active_review(db)


def _guard_status(db):
    row=db.execute('SELECT value FROM config WHERE key=?',(GUARD_KEY,)).fetchone()
    return json.loads(row[0]) if row else None


def _latch_guard(error):
    global _guard_error
    _guard_error=str(error);_auto_guard_blocked.set()
    # A small independent record belongs to the active database, not the stale
    # in-flight snapshot, so epoch/state conflicts cannot silently lose the pause.
    try:
        with get_db() as db:
            db.execute('INSERT OR REPLACE INTO config VALUES (?,?)',(GUARD_KEY,dumps(dict(error=_guard_error))))
    except (OSError,sqlite3.Error,ValueError):
        # The process latch remains authoritative when local storage is unavailable.
        pass


def _clear_guard():
    global _guard_error
    with get_db() as db:db.execute('DELETE FROM config WHERE key=?',(GUARD_KEY,))
    _guard_error=None;_auto_guard_blocked.clear()


def _prepare_attempt(automatic=False,expected_revision=None):
    """One short local transaction captures and registers the exact attempt."""
    from backend.services.plan_recovery import setting,MEMORY,SOURCE_MEMORY,terminal_blockers
    from backend.services.card_import import _source
    runtime=get_config()
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        revision=tuple(_revision(db,for_plan=True));state=_state(db)
        attempted=setting(db,'plan_auto_publication_attempted')
        manual_attempted=setting(db,'plan_manual_publication_attempted')
        started=setting(db,'plan_publication_started_at')
        if automatic:
            if (expected_revision is not None and revision!=tuple(expected_revision) or
                    _auto_guard_blocked.is_set() or _guard_status(db) or state.get('publish_guard') or
                    _review_active(db) or state.get('recovery') and state.get('shared_state')!='published' or
                    state.get('shared_state')=='published' and tuple(state.get('input_revision') or ())==revision or
                    revision==tuple(attempted or ()) or revision==tuple(manual_attempted or ()) or
                    started is not None and time.time()-started<MIN_PUBLISH_INTERVAL):
                return None
        context=dict(state=state,captured=None,runtime=runtime,automatic=automatic,
                     high_water=None,memory=None,source=None,source_control=None)
        try:
            context.update(captured=_capture(db),
                high_water=db.execute("SELECT value FROM config WHERE key='plan_schema_high_water'").fetchone(),
                memory=setting(db,MEMORY),source=_source(db),source_control=setting(db,SOURCE_MEMORY))
            context['snapshot']=_snapshot(context['captured'])
        except (OSError,sqlite3.Error,ValueError,TypeError,KeyError) as exc:context['error']=exc
        key='plan_auto_publication_attempted' if automatic else 'plan_manual_publication_attempted'
        db.execute('INSERT OR REPLACE INTO config VALUES (?,?)',(key,dumps(revision)))
        db.execute("INSERT OR REPLACE INTO config VALUES ('plan_publication_started_at',?)",(dumps(time.time()),))
    return context


def publish_plan(_automatic=False, _expected_revision=None) -> dict:
    try:
        with _publication_lock(_stop if _automatic else None):
            context=_prepare_attempt(_automatic,_expected_revision)
            if context is None:return publication_status()
            _attempt_context.value=context
            if _automatic:_active.set()
            try:return _publish_plan()
            finally:
                _attempt_context.value=None
                if _automatic:_active.clear()
    except _PublicationStopped:
        return None


def preview_recovery_publication():
    from backend.services.plan_recovery import preview
    return preview()


def confirm_recovery_publication(token, request_id, actor, reason, acknowledged):
    from backend.services.plan_recovery import confirm
    return confirm(token,request_id,actor,reason,acknowledged)

def _publish_plan() -> dict:
    context=getattr(_attempt_context,'value',None)
    if context is None:context=_prepare_attempt()
    runtime=context['runtime'];root=Path(require_isolated_path(runtime['share_root'],runtime))
    state=context['state'];captured=context['captured'];local_file=None;attempt_error=None
    guard_blocked=bool(state.get('publish_guard') or _auto_guard_blocked.is_set())
    high_water=context['high_water'];memory=context['memory']
    source=context['source'];source_control=context['source_control']
    from backend.services.plan_recovery import terminal_blockers
    from backend.services.card_import import check_source_control
    try:
        if context.get('automatic'):
            with read_db() as db:
                if _review_active(db):return publication_status()
        if context.get('error'):raise context['error']
        recovering=bool(state.get('recovery') and state['shared_state']!='published')
        if recovering:
            from backend.services.plan_recovery import validate_pending
            validate_pending(state)
        snapshot=context['snapshot'];revision=captured[3]
        state['input_revision']=revision
        try:check_source_control(source,source_control)
        except ValueError as exc:raise PublishGuardError(str(exc)) from exc
        if terminal_blockers(snapshot,captured[4],memory):
            raise PublishGuardError('本地计划与已保存终态冲突，请使用“恢复后发布核查”并人工处理终态，禁止普通发布复活')
        schema=snapshot.get('schema_version',1)
        if schema==2 and memory:
            floors=(('items','leaves','plan_item_id','lifecycle_revision'),
                    ('operation_states','operations','card_op_id','revision'))
            if any(row[rev]<memory[group].get(row[key],{}).get(rev,1)
                   for field,group,key,rev in floors for row in snapshot[field]):
                raise PublishGuardError('本地计划修订落后已保存高水位，请使用“恢复后发布核查”提升修订后发布')
        if high_water and int(high_water[0])>schema:raise PublishGuardError('计划已采用新版本，禁止降级发布')
        if memory and memory.get('schema_version',1)>schema:raise PublishGuardError('计划已有V2控制证据，禁止降级；请恢复V2配置并核查看板升级')
        # This attempt starts from the currently active database epoch. A prior
        # restored publication may carry the backup's epoch; errors before a
        # reservation still belong to this attempt, not to an old in-flight one.
        state['input_revision']=revision
        bound=state.get('publisher_instance_id')
        if bound and bound!=runtime['publisher_instance_id']:raise PublishGuardError('计划发布来源变化，须人工重新绑定')
        current=None
        pointer=Path(_safe_file(str(root),POINTER))
        original_pointer=pointer.read_bytes() if pointer.exists() else None
        context['original_pointer']=original_pointer
        if pointer.exists():
            current_package=read_plan_publication(str(root),POINTER)
            current=current_package['manifest']
            if current['schema_version']>schema:raise PublishGuardError('共享计划已采用新版本，禁止降级发布')
            if current['publisher']!='PlanningPanel' or current['publisher_instance_id']!=runtime['publisher_instance_id']:
                raise PublishGuardError('JJ已有其他正式计划发布来源，拒绝覆盖')
            if schema==2 and current['schema_version']==1:
                from backend.services.coverage_migration import preserve_before_v2
                preserve_before_v2(root,current_package)
        recovered_package=None
        if not pointer.exists():
            recovered_package=_history_when_pointer_missing(root,state)
            if recovered_package:
                current=recovered_package['manifest']
                if current['schema_version']>schema:raise PublishGuardError('历史计划已采用V2，禁止降级发布')
                if schema==2 and current['schema_version']==1:
                    from backend.services.coverage_migration import preserve_before_v2
                    preserve_before_v2(root,recovered_package)
        high=max(state.get('generation',0),current['generation'] if current else 0,(memory or {}).get('generation',0))
        if not recovering and memory and memory['generation']>(current['generation'] if current else 0):
            raise PublishGuardError('共享指针/历史落后已保存高水位，请使用“恢复后发布核查”，禁止普通发布复用代次或覆盖终态')
        if current and state.get('generation',0)<current['generation']:
            # A restored old local state may not silently replace a newer shared plan.
            package=recovered_package or read_plan_publication(str(root),POINTER)
            from backend.services.plan_recovery import read_snapshot
            previous=read_snapshot(package)
            if previous['items']!=snapshot['items'] or (current['schema_version']==2 and previous.get('operation_states')!=snapshot.get('operation_states')):
                raise PublishGuardError('恢复后的本地计划与较新共享计划不同，请先人工核查，未覆盖共享版本')
            # An old package has no capacity fact to contradict; a published extension does.
            if CAPACITY_KEY in previous and previous[CAPACITY_KEY]!=snapshot.get(CAPACITY_KEY):
                raise PublishGuardError('恢复后的本批工时/预计日产量与较新共享计划不同，请先人工核查')
            if CALENDAR_KEY in previous and previous[CALENDAR_KEY]!=snapshot.get(CALENDAR_KEY):
                raise PublishGuardError('恢复后的休息日与较新共享计划不同，请先人工核查')
        reusable=(state.get('snapshot')==snapshot and state.get('shared_state') in ('pending','failed')
                  and state.get('generation',0)>=(current['generation'] if current else 0)
                  and state.get('generation',0)>=(memory or {}).get('generation',0)
                  and state.get('publication_id'))
        if not reusable:
            state=dict(shared_state='pending',generation=high+1,publication_id=str(uuid4()),schema_version=schema,
                published_at=protocol_time(datetime.now(timezone(timedelta(hours=8))).isoformat()),
                publisher_instance_id=runtime['publisher_instance_id'],snapshot=snapshot,input_revision=revision,error=None)
            _save(state)  # Reserve stable identity and data before any shared write.
        else:
            state['input_revision']=revision
            _save(state)
        output=Path(require_isolated_path(runtime['output_dir'],runtime));output.mkdir(parents=True,exist_ok=True)
        local_file=output/('.plan-'+uuid4().hex+'.db')
        _sqlite_snapshot(snapshot,state,local_file)
        raw=local_file.read_bytes();base='计划/JJ/versions/%s-%s'%(state['generation'],state['publication_id'])
        name=base+'.db';manifest_name=base+'.manifest.json'
        manifest=dict(schema_version=schema,publisher='PlanningPanel',publisher_instance_id=runtime['publisher_instance_id'],
            publication_id=state['publication_id'],generation=state['generation'],published_at=state['published_at'],
            files=[dict(path=name,size=len(raw),sha256=hashlib.sha256(raw).hexdigest())])
        _immutable(root,name,raw);_immutable(root,manifest_name,dumps(manifest).encode('utf-8'))
        # Validate all immutable files before switching the one formal pointer.
        from backend.exchange_v1 import _manifest
        _manifest(str(root),manifest_name,schema)
        with activation_lock():
            if recovering:validate_pending(state)
            # Recovery's final check and commit exclude even another local process's
            # business writes. Full package I/O/validation remains outside this short
            # transaction; ordinary publication keeps its existing concurrency model.
            with (get_db() if recovering else read_db()) as db:
                if recovering:db.execute('BEGIN IMMEDIATE')
                if context.get('automatic') and _review_active(db):return publication_status()
                if _revision(db)[0]!=revision[0]:raise PublishGuardError('本地数据库在发布期间恢复/切换，保留原共享指针')
                if recovering and _revision(db,for_plan=True)!=revision:raise PublishGuardError('确认后的本地计划已变化，请重新预览，保留原共享指针')
                if (pointer.read_bytes() if pointer.exists() else None)!=original_pointer:
                    raise PublishGuardError('共享计划指针在发布期间改变，保留新指针并人工核查')
                # Manual recovery has a local attempt too. Install it while replacing
                # so retries use its starting pointer, just like ordinary publication.
                previous_context=getattr(_attempt_context,'value',None)
                _attempt_context.value=context
                try:
                    state['pointer_replace_retries']=_replace_pointer(root,dumps(dict(schema_version=schema,manifest=manifest_name)).encode('utf-8'))
                finally:
                    _attempt_context.value=previous_context
                state.update(shared_state='published',error=None,publish_guard=False)
                if recovering:_save(state,db)
            if not recovering:_save(state)
        _clear_guard()
    except (OSError,ValueError,sqlite3.Error,TypeError,KeyError) as exc:
        state=state or dict(shared_state='pending',generation=0,publication_id=None)
        state.update(shared_state='failed',error=('共享不可用，计划发布失败：' if isinstance(exc,OSError) else '')+str(exc),
            publish_guard=bool(isinstance(exc,PublishGuardError) or guard_blocked or _auto_guard_blocked.is_set()))
        if isinstance(exc,PublishGuardError):_latch_guard(exc)
        try:_save(state)
        except ValueError as conflict:
            attempt_error=str(exc)+'；'+str(conflict)
            if isinstance(conflict,PublishGuardError):_latch_guard(attempt_error)
    finally:
        if local_file and local_file.exists():local_file.unlink()
    result=publication_status()
    if attempt_error:result['error']=attempt_error
    return result


def _automatic_inputs():
    with read_db() as db:
        db.execute('BEGIN')
        revision=tuple(_revision(db,for_plan=True))
        row=db.execute("SELECT value FROM config WHERE key='plan_publication_status'").fetchone()
        state=json.loads(row[0]) if row else dict(shared_state='pending')
        row=db.execute("SELECT value FROM config WHERE key='plan_auto_publication_attempted'").fetchone()
        attempted=tuple(json.loads(row[0])) if row else None
        state=dict(state,recovery_review_active=_review_active(db))
        guard=_guard_status(db)
        if guard:state.update(publish_guard=True,error=guard['error'])
        row=db.execute("SELECT value FROM config WHERE key='plan_manual_publication_attempted'").fetchone()
        state['manual_attempted']=json.loads(row[0]) if row else None
        row=db.execute("SELECT value FROM config WHERE key='plan_publication_started_at'").fetchone()
        state['last_started_at']=json.loads(row[0]) if row else None
    return revision,state,attempted


class _AutoPublisher:
    """One attempt per stable local plan revision; no timer based failure retries."""
    def __init__(self):
        self.revision=None
        self.stable_since=None
        self.attempted=None

    def tick(self, now=None):
        now=time.monotonic() if now is None else now
        revision,state,attempted=_automatic_inputs()
        if revision!=self.revision:
            self.revision=revision;self.stable_since=now
        # An observation may precede a successful manual publish. Only writers
        # holding the publication mutex may change the process guard latch.
        if _auto_guard_blocked.is_set() or state.get('publish_guard'):
            # Only a successful manual publication clears this process latch.
            return
        if state.get('recovery_review_active') or state.get('recovery') and state.get('shared_state')!='published':return
        if state.get('shared_state')=='published' and tuple(state.get('input_revision') or ())==revision:return
        if revision in (self.attempted,attempted) or now-self.stable_since<DEBOUNCE_SECONDS:return
        if revision==tuple(state.get('manual_attempted') or ()):return
        if state.get('last_started_at') is not None and time.time()-state['last_started_at']<MIN_PUBLISH_INTERVAL:return
        return publish_plan(_automatic=True,_expected_revision=revision)


def _worker():
    global _worker_error
    publisher=_AutoPublisher()
    while not _stop.is_set():
        try:
            publisher.tick();_worker_error=None
        except Exception as exc:
            # A failed observation does not invent or acknowledge a revision.
            _worker_error=str(exc)
        _wake.wait(1)
        _wake.clear()


def start():
    global _worker_thread
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():return
        _stop.clear();_wake.set()
        _worker_thread=threading.Thread(target=_worker,name='plan-publication',daemon=True)
        _worker_thread.start()


def stop():
    global _worker_thread
    with _worker_lock:
        _stop.set();_wake.set()
        if _worker_thread:_worker_thread.join(timeout=9)
        if _worker_thread and _worker_thread.is_alive():raise RuntimeError('计划发布任务尚未停止')
        _worker_thread=None


def cleanup_versions():
    with _publication_lock(),activation_lock():return _cleanup_versions()


def _cleanup_versions():
    from backend.database import get_config as setting,set_config
    from backend.services.retention import rotate_versions
    if time.time()<float(setting('plan_retention_due_at') or 0):return dict(unchanged=True)
    if not setting('plan_retention_requested'):return dict(unchanged=True)
    runtime=get_config();root=Path(require_isolated_path(runtime['share_root'],runtime))
    with read_db() as db:state=_state(db)
    protected=list(runtime.get('restore_protected_publications',[]))
    if state.get('shared_state') in ('pending','failed'):protected.append(state.get('publication_id'))
    options=dict(keep=runtime.get('version_keep',20),grace_hours=runtime.get('version_grace_hours',24),protected=protected)
    preview=rotate_versions(str(root),POINTER,**options)
    cleanup=rotate_versions(str(root),POINTER,apply=True,**options) if not preview['errors'] else preview
    set_config('plan_retention_status',dumps(cleanup))
    if not cleanup['errors']:set_config('plan_retention_requested','0')
    set_config('plan_retention_due_at',str(time.time()+(60 if cleanup['errors'] else 3600)))
    return cleanup
