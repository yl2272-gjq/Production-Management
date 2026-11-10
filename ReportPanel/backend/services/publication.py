"""Cumulative per-unit actuals. Durable debt belongs to each mutation's database."""
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, ExitStack
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4, UUID

from backend import database
from backend.exchange_v1 import read_publication, _safe_file, PublicationError
from backend.exchange_v2 import read_publication
from backend.runtime_config import get_config, require_isolated_path
from backend.protocol_time import protocol_time

UNITS = ('JJ','HGX','PQ','CG','ZL')
_LOCKS = {u:threading.RLock() for u in UNITS}
_wake = threading.Event()
_stop = threading.Event()
_active = threading.Event()
_worker_thread = None
_worker_lock = threading.Lock()
DEBOUNCE_SECONDS = .5
RETRY_SECONDS = 30
MAX_RETRY_SECONDS = 3600
_worker_errors = {}
DDL = '''
CREATE TABLE ActualRow (
 record_id TEXT PRIMARY KEY, card_op_id TEXT NOT NULL, unit_code TEXT NOT NULL,
 channel TEXT NOT NULL CHECK(channel IN ('production','quality','direct')),
 production_qty TEXT NOT NULL, qualified_qty TEXT NOT NULL, scrap_qty TEXT NOT NULL,
 recorded_at TEXT NOT NULL, revision INTEGER NOT NULL, voided INTEGER NOT NULL CHECK(voided IN (0,1)),
 task_publication_id TEXT NOT NULL, task_generation INTEGER NOT NULL);
CREATE TABLE Coverage (
 source_kind TEXT NOT NULL, unit_code TEXT NOT NULL, channel TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('ok','never_connected','refresh_failed','unsupported')),
 last_success_publication_id TEXT, last_success_at TEXT, covered_card_op_ids_json TEXT NOT NULL,
 available INTEGER NOT NULL CHECK(available IN (0,1)), PRIMARY KEY(source_kind,unit_code,channel));
CREATE TABLE PackageMeta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
'''
DDL_V2=DDL+'''CREATE TABLE ChannelState(unit_code TEXT NOT NULL,channel TEXT NOT NULL,
enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),changed_at TEXT,PRIMARY KEY(unit_code,channel));'''

def actual_capability():
    cfg=get_config();enabled=cfg.get('actual_v2_enabled') is True and cfg.get('dashboard_actual_v2_confirmed') is True
    if enabled:
        try:
            source=cfg['publisher_instance_id'];target=cfg['dashboard_actual_v2_target_instance_id'];approval=cfg['actual_v2_approval']
            if (str(UUID(source))!=source or str(UUID(target))!=target or cfg['actual_v2_source_instance_id']!=source or
                not isinstance(approval,dict) or approval.get('feature')!='actual_v2' or approval.get('source_instance_id')!=source or
                approval.get('target_instance_id')!=target or approval.get('units')!=list(UNITS)):raise ValueError('能力实例未绑定')
            if any(not isinstance(approval.get(k),str) or not approval[k].strip() for k in ('confirmed_version','confirmed_by','confirmed_at','evidence')):raise ValueError('部署确认缺失')
            stamp=datetime.fromisoformat(approval['confirmed_at'])
            if stamp.tzinfo is None or stamp.utcoffset() is None:raise ValueError('确认时间缺时区')
        except (ValueError,KeyError,TypeError,AttributeError):enabled=False
    return dict(enabled=enabled,message='' if enabled else '实际V2尚未启用：须先升级看板并保存实例、版本、人员、时间与证据确认清单')


def timestamp():
    return protocol_time(datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='microseconds'))


def root_path():
    cfg=get_config()
    return require_isolated_path(database.get_setting('actual_publication_root') or cfg['share_root'], cfg)


def _check_unit(unit):
    if unit not in UNITS: raise ValueError('未知发布单位')


def _state(unit):
    with database.get_db('report') as conn:
        row=conn.execute('SELECT body_json FROM publication_state WHERE unit_code=?',(unit,)).fetchone()
    return json.loads(row[0]) if row else dict(unit_code=unit,generation=0,last_success_at=None,
        last_error=None,last_attempt_at=None,publication_id=None)


def _save_state(state):
    with database.get_db('report') as conn:
        conn.execute('INSERT OR REPLACE INTO publication_state VALUES (?,?)',
                     (state['unit_code'],json.dumps(state,ensure_ascii=False)))


def _watermarks(unit):
    result={}
    for key in ('report','qc'):
        with closing(readonly(database.db_path(key))) as conn:
            row=conn.execute('SELECT requested,published FROM publication_outbox WHERE unit_code=?',(unit,)).fetchone()
            result[key]=tuple(row) if row else (0,0)
    return result


def get_publication_status(unit_code):
    _check_unit(unit_code)
    with database.BUSINESS_LOCK:
        state=_state(unit_code)
        if unit_code in _worker_errors: state.update(worker_error=_worker_errors[unit_code])
        from backend.services import first_article_exchange
        wanted=first_article_exchange.extensions(unit_code)
        first_article_fingerprint=None
        try:
            marks=_watermarks(unit_code)
            if first_article_exchange.KEY in wanted:
                with closing(readonly(database.QC_DB_PATH)) as qc:
                    first_article_fingerprint=first_article_exchange.content_fingerprint(qc,unit_code)
        except sqlite3.Error as exc:
            return dict(state,pending=True,publish_state='pending',watermarks=None,source_error=str(exc))
        pending=(any(a>b for a,b in marks.values()) or bool(state.get('inflight'))
                 or state.get('extensions',[])!=wanted
                 or (first_article_exchange.KEY in wanted
                     and state.get('first_article_fingerprint')!=first_article_fingerprint))
        return dict(state,pending=pending,publish_state='pending' if pending else
                    ('published' if state['last_success_at'] else 'never_published'),watermarks=marks)


def request_publication(unit_code):
    """Call after commit; mark_publication must already be in the owning transaction."""
    _check_unit(unit_code)
    _wake.set()


def readonly(path):
    conn=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
    conn.row_factory=sqlite3.Row
    return conn


def snapshot_sources(directory):
    """Pin both WAL read views under the write gate, then copy/check without that gate."""
    paths={}; times={}
    with database.SNAPSHOT_LOCK, ExitStack() as stack:
        sources={}
        with database.BUSINESS_LOCK:
            for key in ('report','qc'):
                source=stack.enter_context(closing(readonly(database.db_path(key))))
                if source.execute('PRAGMA journal_mode').fetchone()[0]!='wal':
                    raise ValueError('一致快照要求两个权威库均为WAL模式')
                source.execute('BEGIN')
                source.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()  # establish snapshot now
                sources[key]=source
            frozen_at=timestamp()
        for key in ('report','qc'):
            path=os.path.join(directory,key+'.db')
            with closing(sqlite3.connect(path)) as dest:
                sources[key].backup(dest,pages=256)
            database.verify_sqlite_file(path)
            paths[key]=path; times[key]=frozen_at
    return paths,times


def _export(unit,target,snapshots,times,extensions=None):
    schema=2 if actual_capability()['enabled'] else 1
    with closing(readonly(snapshots['report'])) as report, closing(readonly(snapshots['qc'])) as qc:
        row=report.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit,)).fetchone()
        source=json.loads(row[0]) if row else {}; version=source.get('version')
        maps={r['card_op_id']:dict(r) for r in report.execute("SELECT card_op_id,active FROM op_mapping WHERE source_kind='card' AND unit_code=?",(unit,))}
        scopes=[scope for r in report.execute('SELECT scopes_json FROM accounts WHERE enabled=1')
                for scope in json.loads(r[0]) if scope['unit_code']==unit]
        channels=('direct',) if unit in ('CG','ZL') else ('production','quality')
        covered={c:[r[0] for r in report.execute('SELECT card_op_id FROM channel_coverage WHERE unit_code=? AND channel=? ORDER BY card_op_id',(unit,c))] for c in channels}
        from backend.services.coverage_migration import setting
        migrated=setting(report,'coverage_migration:'+unit) or {}
        refreshed=setting(report,'coverage_migration_refresh:'+unit) or {}
        anchors={}
        for channel,anchor in migrated.get('coverage',{}).items():
            if channel not in refreshed and anchor['available']:
                # Only the proven old subset gets the old success pair. New local
                # members can become available after a new successful check.
                covered[channel]=anchor['covered'];anchors[channel]=anchor
        available={c:bool(version and covered[c]) for c in channels}
        rows=[]
        for prefix,conn,table in (('report',report,'operation_reports'),('qc',qc,'qc_reports')):
            for r in conn.execute('SELECT * FROM '+table+' WHERE card_op_id IS NOT NULL AND unit_code=?',(unit,)):
                channel=r['mode'];oid=r['card_op_id']
                if channel not in channels or oid not in maps or not version:
                    raise ValueError('正式登记与卡目录/单位/通道不一致')
                p=r['quantity'] if channel=='production' else 0
                q=r['qualified_qty'] if channel!='production' else 0
                s=(r['rejected_qty'] if prefix=='qc' else r['scrap_qty']) if channel!='production' else 0
                if any(type(v) is not int or v<0 for v in (p,q,s)): raise ValueError('登记数量无效，不能截断')
                recorded=datetime.fromisoformat(r['reported_at'])
                if recorded.tzinfo is None: recorded=recorded.replace(tzinfo=timezone(timedelta(hours=8)))
                rows.append((prefix+':'+r['record_uid'],oid,unit,channel,str(p),str(q),str(s),recorded.isoformat(),
                             r['revision'],r['voided'],version['publication_id'],version['generation']))
        meta=dict(schema_version=schema,unit_code=unit,task_version=version,source_times=times)
        from backend.services import first_article_exchange
        wanted=first_article_exchange.extensions(unit) if extensions is None else extensions
        if first_article_exchange.KEY in wanted:
            # Same frozen QC snapshot as ActualRow; no task version means no card identities to cover.
            meta[first_article_exchange.KEY]=first_article_exchange.build(qc,unit,maps if version else {})
        with closing(sqlite3.connect(target)) as dest:
            dest.executescript(DDL_V2 if schema==2 else DDL)
            dest.executemany('INSERT INTO ActualRow VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',rows)
            for channel in channels:
                valid=available[channel]
                dest.execute('INSERT INTO Coverage VALUES (?,?,?,?,?,?,?,?)',('actual',unit,channel,
                    'ok' if valid else 'never_connected',None,None,
                    json.dumps(covered[channel] if valid else []),int(valid)))
                if schema==2:
                    channel_state=report.execute('SELECT enabled,changed_at FROM ChannelState WHERE unit_code=? AND channel=?',(unit,channel)).fetchone()
                    dest.execute('INSERT INTO ChannelState VALUES (?,?,?,?)',(unit,channel,channel_state[0] if channel_state else 0,channel_state[1] if channel_state else None))
            dest.executemany('INSERT INTO PackageMeta VALUES (?,?)',[(k,json.dumps(v,ensure_ascii=False)) for k,v in meta.items()])
            dest.commit()
    database.verify_sqlite_file(target)
    return dict(meta,record_count=len(rows),covered_card_op_ids=covered,
                coverage_verified=source.get('state')=='ok' and not source.get('error'),migration_anchors=anchors)


def export_actuals(unit_code,target_path):
    _check_unit(unit_code);target_path=require_isolated_path(target_path,get_config())
    if os.path.exists(target_path): raise ValueError('导出目标必须为新文件')
    with database.SNAPSHOT_LOCK, tempfile.TemporaryDirectory(dir=database.DATA_DIR,prefix='actual-export-') as folder:
        snapshots,times=snapshot_sources(folder)
        return _export(unit_code,target_path,snapshots,times)


def _write_json(path,value):
    with open(path,'x',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False,separators=(',',':'))
        stream.flush();os.fsync(stream.fileno())


def _switch_pointer(root,pointer,value):
    path=_safe_file(root,pointer);temp=path+'.tmp-'+uuid4().hex
    try:
        _write_json(temp,value);os.replace(temp,path)
    finally:
        if os.path.exists(temp): os.remove(temp)


def _acknowledge(state, marks, pid, published_at):
    with database.BUSINESS_LOCK:
        for key,(requested,_) in marks.items():
            with database.get_db(key) as conn:
                conn.execute('UPDATE publication_outbox SET published=MAX(published,?) WHERE unit_code=?',(requested,state['unit_code']))
        state.update(last_success_at=published_at,publication_id=pid,last_error=None,code=None,message=None,details={},inflight=False,retention_pending=True,retention_due_at=0,
                     failure_count=0,next_retry_at=0,
                     extensions=state.get('reserved_extensions',state.get('extensions',[])),
                     first_article_fingerprint=state.get('reserved_first_article_fingerprint'))
        _worker_errors.pop(state['unit_code'],None)
        _save_state(state)


def _history_when_pointer_missing(root,unit,state):
    from backend.exchange_v1 import _manifest,_json_file
    with os.scandir(root):pass
    folder=Path(root)/'报工数据'/unit/'versions';packages=[]
    if folder.exists():
        with os.scandir(str(folder)) as entries:names=sorted(e.name for e in entries if e.name.endswith('.manifest.json'))
        for name in names:
            relative='报工数据/'+unit+'/versions/'+name;schema=_json_file(root,relative).get('schema_version')
            if type(schema) is not int or schema not in (1,2):raise ValueError('历史报工schema不支持')
            m,files=_manifest(root,relative,schema)
            if m['publisher']!='ReportPanel' or m['publisher_instance_id']!=get_config()['publisher_instance_id']:raise ValueError('历史报工来源不同，禁止猜测代次')
            packages.append(dict(manifest=m,files=files))
    if not packages:
        if state.get('generation',0):raise ValueError('报工指针和已验证历史均缺失，须人工核查')
        return None
    versions={}
    for package in packages:
        m=package['manifest']
        if m['generation'] in versions and versions[m['generation']]!=m['publication_id']:raise ValueError('历史报工同代次冲突')
        versions[m['generation']]=m['publication_id']
    return max(packages,key=lambda package:package['manifest']['generation'])


def publish_now(unit_code):
    _check_unit(unit_code)
    with _LOCKS[unit_code]:
        state=_state(unit_code);state['last_attempt_at']=timestamp()
        try:
            from backend.services.restore import reconciliation_guard
            blocked=reconciliation_guard()
            if blocked:return blocked
            root=root_path();cfg=get_config();pointer='报工数据/'+unit_code+'/current.json';shared=None;shared_package=None
            if cfg.get('actual_v2_enabled') is True and not actual_capability()['enabled']:
                raise PublicationError('capability_required','实际V2缺少有效看板部署确认，整次未发布')
            if state.get('publisher_instance_id') and state['publisher_instance_id']!=cfg['publisher_instance_id']:
                raise ValueError('本地发布实例与配置不一致，需要显式绑定')
            if os.path.isfile(_safe_file(root,pointer)):
                shared_package=read_publication(root,pointer);shared=shared_package['manifest']
                if shared['publisher']!='ReportPanel' or shared['publisher_instance_id']!=cfg['publisher_instance_id']:
                    raise ValueError('报工发布来源变化，需要显式绑定')
                if state.get('inflight') and shared['publication_id']==state.get('reserved_publication_id'):
                    _acknowledge(state,state['reserved_watermarks'],shared['publication_id'],shared['published_at'])
            else:
                shared_package=_history_when_pointer_missing(root,unit_code,state)
                shared=shared_package['manifest'] if shared_package else None
            schema=2 if actual_capability()['enabled'] else 1
            if schema<state.get('schema_version',1) or shared and schema<shared['schema_version']:raise ValueError('已启用实际V2，禁止回退V1；须匹配权威数据、控制高水位及配置受控回退')
            if schema==2 and shared_package and shared['schema_version']==1:
                from backend.services.coverage_migration import preserve_before_v2
                preserve_before_v2(root,shared_package,unit_code)
            if state.get('inflight') and state.get('reserved_publication_id') and (not shared or shared['generation']<state['generation'] or shared['publication_id']==state['reserved_publication_id']):
                # A complete immutable candidate survives failed pointer replacement.
                # Publish that exact snapshot; later authority mutations retain their debt.
                stem='报工数据/%s/versions/%d-%s'%(unit_code,state['generation'],state['reserved_publication_id'])
                manifest_name=stem+'.manifest.json'
                if os.path.isfile(_safe_file(root,manifest_name)):
                    candidate=stem+'.retry-'+uuid4().hex+'.json'
                    try:
                        _write_json(_safe_file(root,candidate),dict(schema_version=schema,manifest=manifest_name))
                        reserved=read_publication(root,candidate)['manifest']
                    finally:
                        if os.path.exists(_safe_file(root,candidate)):os.remove(_safe_file(root,candidate))
                    if any(reserved.get(k)!=v for k,v in dict(publication_id=state['reserved_publication_id'],generation=state['generation'],publisher_instance_id=cfg['publisher_instance_id'],publisher='ReportPanel',unit_code=unit_code,schema_version=schema).items()):
                        raise ValueError('待重试候选身份不符，保留共享指针')
                    _switch_pointer(root,pointer,dict(schema_version=schema,manifest=manifest_name))
                    _acknowledge(state,state['reserved_watermarks'],reserved['publication_id'],reserved['published_at'])
                    return dict(get_publication_status(unit_code),ok=True,unchanged=False)
            with tempfile.TemporaryDirectory(dir=database.DATA_DIR,prefix='actual-publish-') as folder:
                snapshots,times=snapshot_sources(folder)
                from backend.services import first_article_exchange
                wanted=first_article_exchange.extensions(unit_code)
                first_article_fingerprint=None
                if first_article_exchange.KEY in wanted:
                    with closing(readonly(snapshots['qc'])) as qc:
                        first_article_fingerprint=first_article_exchange.content_fingerprint(qc,unit_code)
                marks={}
                for key in ('report','qc'):
                    with closing(readonly(snapshots[key])) as conn:
                        row=conn.execute('SELECT requested,published FROM publication_outbox WHERE unit_code=?',(unit_code,)).fetchone()
                        marks[key]=tuple(row) if row else (0,0)
                with database.BUSINESS_LOCK:
                    if os.path.isfile(_safe_file(root,pointer)) and not any(a>b for a,b in marks.values()) and state['last_success_at'] and shared and shared['publication_id']==state['publication_id'] and shared['schema_version']==schema and state.get('extensions',[])==wanted and (first_article_exchange.KEY not in wanted or state.get('first_article_fingerprint')==first_article_fingerprint):
                        return dict(get_publication_status(unit_code),ok=True,unchanged=True)
                    state['generation']=max(state['generation'],shared['generation'] if shared else 0)+1
                    pid=str(uuid4())
                    state.update(inflight=True,reserved_publication_id=pid,reserved_watermarks=marks,schema_version=schema,reserved_extensions=wanted,
                                 reserved_first_article_fingerprint=first_article_fingerprint)
                    state['publisher_instance_id']=cfg['publisher_instance_id'];_save_state(state)
                now=timestamp()
                stem='报工数据/%s/versions/%d-%s'%(unit_code,state['generation'],pid)
                os.makedirs(_safe_file(root,'报工数据/'+unit_code+'/versions'),exist_ok=True)
                tmp=os.path.join(folder,'actuals.db');meta=_export(unit_code,tmp,snapshots,times,wanted)
                with closing(sqlite3.connect(tmp)) as dest:
                    dest.execute('UPDATE Coverage SET last_success_publication_id=?,last_success_at=? WHERE available=1',(pid,now))
                    for channel,anchor in meta['migration_anchors'].items():
                        dest.execute('UPDATE Coverage SET last_success_publication_id=?,last_success_at=? WHERE channel=? AND available=1',
                                     (anchor['publication_id'],anchor['published_at'],channel))
                    if schema==2 and shared_package:
                        old_path=next(iter(shared_package['files']))
                        prior_path=os.path.join(folder,'prior-actuals.db')
                        Path(prior_path).write_bytes(shared_package['files'][old_path])
                        with closing(readonly(prior_path)) as prior:
                            prior.row_factory=sqlite3.Row
                            old_coverage={r['channel']:dict(r) for r in prior.execute('SELECT * FROM Coverage')}
                        for channel,enabled in dest.execute('SELECT channel,enabled FROM ChannelState').fetchall():
                            old=old_coverage.get(channel)
                            current=dest.execute('SELECT available,covered_card_op_ids_json FROM Coverage WHERE channel=?',(channel,)).fetchone()
                            if (not enabled or not meta['coverage_verified']) and old and old['available'] and current[0] and json.loads(current[1])==json.loads(old['covered_card_op_ids_json']):
                                dest.execute('UPDATE Coverage SET last_success_publication_id=?,last_success_at=? WHERE channel=?',(old['last_success_publication_id'],old['last_success_at'],channel))
                    dest.commit()
                name=stem+'.db';final=_safe_file(root,name);upload=final+'.tmp'
                try:
                    with open(tmp,'rb') as src,open(upload,'xb') as dst:
                        payload=src.read();dst.write(payload);dst.flush();os.fsync(dst.fileno())
                    database.verify_sqlite_file(upload);os.replace(upload,final)
                finally:
                    if os.path.exists(upload): os.remove(upload)
                version=meta['task_version'] or {}
                manifest=dict(schema_version=schema,publisher='ReportPanel',publisher_instance_id=cfg['publisher_instance_id'],
                    publication_id=pid,generation=state['generation'],published_at=now,unit_code=unit_code,
                    task_publication_id=version.get('publication_id'),task_generation=version.get('generation'),source_times=times,
                    files=[dict(path=name,size=len(payload),sha256=hashlib.sha256(payload).hexdigest())])
                manifest_name=stem+'.manifest.json';_write_json(_safe_file(root,manifest_name),manifest)
                candidate=stem+'.candidate.json'
                _write_json(_safe_file(root,candidate),dict(schema_version=schema,manifest=manifest_name))
                try: read_publication(root,candidate)
                finally: os.remove(_safe_file(root,candidate))
            _switch_pointer(root,pointer,dict(schema_version=schema,manifest=manifest_name))
            _acknowledge(state,marks,pid,now)
            return dict(get_publication_status(unit_code),ok=True,unchanged=False)
        except Exception as exc:
            _record_failure(unit_code, exc, state)
            return dict(get_publication_status(unit_code),ok=False)


def _record_failure(unit, exc, state=None):
    _worker_errors[unit] = str(exc)
    try:
        state = state or _state(unit)
        failures = state.get('failure_count',0)+1
        state.update(last_error=str(exc),code=getattr(exc,'code','publish_failed'),message=str(exc),details=dict(unit_code=unit),last_failure_at=timestamp(),failure_count=failures,
            next_retry_at=time.time()+min(MAX_RETRY_SECONDS,RETRY_SECONDS*2**min(failures-1,10)))
        _save_state(state)
    except Exception:
        pass  # process-visible worker_error remains readable if persistence failed


def _publish_pending_once():
    for unit in UNITS:
        if _stop.is_set(): break
        try:
            status = get_publication_status(unit)
            if status['pending'] and time.time() >= status.get('next_retry_at',0):
                publish_now(unit)
            cleanup_versions(unit)
        except Exception as exc:
            _record_failure(unit, exc)


def cleanup_versions(unit):
    from backend.services.retention import rotate_versions
    with _LOCKS[unit]:
        state=_state(unit)
        if not state.get('last_success_at') or time.time()<state.get('retention_due_at',0):return dict(unchanged=True)
        cfg=get_config();root=root_path();pointer='报工数据/'+unit+'/current.json'
        protected=list(cfg.get('restore_protected_publications',[]))
        if state.get('inflight'):protected.append(state.get('reserved_publication_id'))
        options=dict(keep=cfg.get('version_keep',20),grace_hours=cfg.get('version_grace_hours',24),protected=protected)
        preview=rotate_versions(root,pointer,**options)
        cleanup=rotate_versions(root,pointer,apply=True,**options) if not preview['errors'] else preview
        state['retention_status']=cleanup
        if not cleanup['errors']:state['retention_pending']=False
        state['retention_due_at']=time.time()+(60 if cleanup['errors'] else 3600)
        _save_state(state);return cleanup


def _worker():
    while not _stop.is_set():
        _wake.wait(RETRY_SECONDS)
        if _stop.is_set(): break
        _wake.clear()
        if _stop.wait(DEBOUNCE_SECONDS): break
        _active.set()
        try:
            _publish_pending_once()
        finally: _active.clear()


def start():
    global _worker_thread
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive(): return
        _stop.clear();_wake.set()
        _worker_thread=threading.Thread(target=_worker,name='actual-publication',daemon=True);_worker_thread.start()


def stop():
    global _worker_thread
    with _worker_lock:
        _stop.set();_wake.set()
        if _worker_thread: _worker_thread.join(timeout=10)
        if _worker_thread and _worker_thread.is_alive(): raise RuntimeError('发布任务尚未停止')
        _worker_thread=None


def wait_idle(timeout=15):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if not _active.is_set() and all(not get_publication_status(u)['pending'] for u in UNITS): return True
        time.sleep(.02)
    return False
