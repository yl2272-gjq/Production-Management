"""Debounced ledger mirror and retryable daily copies. Remote I/O holds no DB lock."""
import csv
import errno
import json
import os
from datetime import datetime
from pathlib import Path
import tempfile
import threading
import time
from backend import database
from backend.runtime_config import get_config
from backend.services.ledger_export import export_ledger_xlsx,validate_ledger_export,LedgerNotExportable
from backend.services.mirror_store import atomic_put,rotate_latest,clean_temp,prune_daily,digest,check_cancel,MirrorCancelled,is_file_in_use

_wake=threading.Event();_stop=threading.Event();_worker_lock=threading.Lock();_sync_lock=threading.Lock()
_worker_thread=None
_observed=None;_stable_since=None;_binding=None;_state={}


def _setting(db,key,default=None):
    row=db.execute('SELECT value FROM config WHERE key=?',(key,)).fetchone()
    return json.loads(row[0]) if row else default


def _save(db,key,value):
    raw=json.dumps(value,ensure_ascii=False,sort_keys=True)
    old=db.execute('SELECT value FROM config WHERE key=?',(key,)).fetchone()
    if not old or old[0]!=raw:db.execute('INSERT OR REPLACE INTO config(key,value) VALUES (?,?)',(key,raw))


def _inputs():
    global _binding,_observed,_stable_since,_state
    cfg=get_config();mirror=cfg.get('backup_mirror_dir')
    with database.read_db() as db:
        epoch=db.execute('SELECT epoch FROM query_revision WHERE singleton=1').fetchone()[0]
        binding=(database.DB_PATH,epoch,mirror,cfg['publisher_instance_id'])
        if binding!=_binding:
            _binding=binding;_observed=None;_stable_since=None
            saved=_setting(db,'ledger_mirror_status',{})
            _state=saved if saved.get('mirror_dir')==mirror and saved.get('ledger_epoch')==epoch else {}
            _state=dict(_state,ledger_epoch=epoch)
        revision=_setting(db,'auto_receive_hours_revision',0)
        batches=[dict(r) for r in db.execute('SELECT * FROM work_hours_change_batches WHERE synced_at IS NULL ORDER BY created_at,batch_id')]
    return cfg,int(revision),batches


def status():
    cfg,revision,batches=_inputs()
    state=dict(enabled=bool(cfg.get('backup_mirror_dir')),mirror_dir=cfg.get('backup_mirror_dir'),ledger_synced_at=None,
               ledger_rows=0,ledger_revision=None,pending_batches=len(batches),daily_synced_date=None,
               last_error=None,next_retry_at=None,failure_count=0,warning=False,error_code=None,ledger_issues=[],ledger_issue_count=0)
    state.update(_state);state.update(enabled=bool(cfg.get('backup_mirror_dir')),pending_batches=len(batches))
    overdue=any(time.time()-datetime.fromisoformat(b['created_at']).timestamp()>3600 for b in batches)
    from backend.services.backup_service import mirror_pending_daily,get_backup_dir
    overdue=overdue or any(time.time()-(Path(get_backup_dir())/name).stat().st_mtime>3600 for name in mirror_pending_daily())
    state['warning']=bool(state['enabled'] and (state.get('last_error') or overdue))
    return state


def _pending_daily(cfg):
    from backend.services.backup_service import get_backup_dir
    if not cfg.get('backup_mirror_dir'):return []
    with database.read_db() as db:receipts=_setting(db,'ledger_mirror_daily_receipts',{})
    key=cfg['backup_mirror_dir']
    return [p for p in sorted(Path(get_backup_dir()).glob('scheduler_daily_*.db')) if receipts.get(key,{}).get(p.name)!=digest(p)]


def sync_once(now):
    global _observed,_stable_since,_state
    with _sync_lock:
        cfg,revision,batches=_inputs()
        if not cfg.get('backup_mirror_dir'):return status()
        if revision!=_observed:_observed=revision;_stable_since=now
        if _state.get('next_retry_at') is not None and now<_state['next_retry_at']:return status()
        root=Path(cfg['backup_mirror_dir'])
        share_unavailable=False
        def remote_call(operation,*args,**kwargs):
            nonlocal share_unavailable
            try:return operation(*args,**kwargs)
            except OSError as exc:
                # Classify only remote operations: local export/validation errors
                # with the same errno must retain exponential backoff.
                paths=[Path(p) for p in (exc.filename,getattr(exc,'filename2',None)) if p]
                remote_paths=all(p==root or root in p.parents for p in paths)
                share_unavailable=(getattr(exc,'winerror',None) in (53,64,67,1231,1232,1222,1236,2250,121) or
                    remote_paths and (getattr(exc,'winerror',None)==3 or
                    exc.errno in (errno.ENOENT,errno.ENOTDIR,errno.ENETDOWN,errno.ENETUNREACH,
                                  errno.ENETRESET,errno.ECONNABORTED,errno.ECONNRESET,
                                  errno.ENOTCONN,errno.EHOSTUNREACH,errno.ETIMEDOUT)))
                raise
        try:
            check_cancel(_stop.is_set)
            # exists() can hide a disconnected share as a missing directory.
            # A missing root is valid only when its parent is accessible.
            try:
                try:os.stat(root)
                except OSError as exc:
                    missing=(getattr(exc,'winerror',None) in (2,3) or
                             os.name!='nt' and exc.errno==errno.ENOENT)
                    if not missing:raise
                    check_cancel(_stop.is_set)
                    os.stat(root.parent)
            except OSError:
                share_unavailable=True
                raise
            check_cancel(_stop.is_set)
            for directory in (root/'台账',root/'台账/变化日志',root/'计划/每日'):remote_call(clean_temp,directory,cancel=_stop.is_set)
            if now-_stable_since>=10:
                with tempfile.TemporaryDirectory() as folder:
                    local=Path(folder)
                    with database.get_db() as db:
                        revision=int(_setting(db,'auto_receive_hours_revision',0))
                        pending=[dict(r) for r in db.execute('SELECT * FROM work_hours_change_batches ORDER BY created_at,batch_id')
                                 if r['synced_at'] is None or r['batch_id'] in _state.get('ledger_unverified_batches',[])]
                        logs={b['batch_id']:[dict(r) for r in db.execute('SELECT * FROM work_hours_changes WHERE batch_id=? ORDER BY id',(b['batch_id'],))] for b in pending}
                        blocked=_state.get('error_code')=='ledger_not_exportable' and _state.get('ledger_checked_revision')==revision
                        rows=[dict(r) for r in db.execute('SELECT * FROM work_hours ORDER BY id')]
                    meta=None
                    if _state.get('ledger_revision')!=revision and not blocked:
                        try:
                            meta=export_ledger_xlsx(rows,local/'ledger.xlsx',revision=revision)
                        except LedgerNotExportable as exc:
                            meta=dict(revision=revision)
                            check=exc.check
                        else:check=validate_ledger_export(local/'ledger.xlsx',meta['rows'],rows)
                    with database.get_db() as db:
                        current_revision=int(_setting(db,'auto_receive_hours_revision',0))
                    if current_revision!=revision:
                        _observed=None;_stable_since=None
                        return status()
                    stamp=datetime.now().astimezone().isoformat()
                    if meta is not None:
                        if not check['exportable']:
                            _state.update(error_code='ledger_not_exportable',ledger_checked_revision=meta['revision'],ledger_issues=check['issues'],ledger_issue_count=check['issue_count'])
                        else:
                            meta.update(epoch=_state['ledger_epoch'],generated_at=stamp,source_batches=[b['batch_id'] for b in pending])
                            try:
                                meta=remote_call(rotate_latest,root/'台账',local/'ledger.xlsx','最新台账.xlsx','上一版台账.xlsx',meta,cancel=_stop.is_set)
                            except OSError as exc:
                                if not is_file_in_use(exc):raise
                                _state.update(error_code='ledger_file_in_use',ledger_sha256=getattr(exc,'ledger_sha256',_state.get('ledger_sha256','')))
                            else:
                                _state.update(ledger_synced_at=stamp,ledger_rows=meta['rows'],ledger_revision=meta['revision'],ledger_sha256=meta['sha256'],error_code=None,ledger_issues=[],ledger_issue_count=0,ledger_checked_revision=meta['revision'])
                    verified=True
                    if pending:
                        try:_state['ledger_sha256']=remote_call(digest,root/'台账/最新台账.xlsx')
                        except OSError as exc:
                            if not (is_file_in_use(exc) or isinstance(exc,FileNotFoundError)):raise
                            verified=False
                    for batch in pending:
                        name=datetime.fromisoformat(batch['created_at']).strftime('%Y%m%d-%H%M%S')+'-'+batch['kind']+'-'+batch['batch_id'][:8]+'.csv'
                        file=local/name
                        fields=['action','part_no','op_no','work_type','field','old_value','new_value']
                        with file.open('w',encoding='utf-8-sig',newline='') as out:
                            writer=csv.writer(out);writer.writerow(['batch',json.dumps(dict(batch,ledger_export_error=_state.get('error_code')),ensure_ascii=False)]);writer.writerow(['ledger_sha256',_state.get('ledger_sha256',''),'已核验' if verified else '未核验（上次确认）']);writer.writerow(fields)
                            for row in logs[batch['batch_id']]:writer.writerow([row[f] for f in fields])
                        remote_call(atomic_put,file,root/'台账/变化日志',name,cancel=_stop.is_set)
                        with database.get_db() as db:
                            check_cancel(_stop.is_set)
                            db.execute('UPDATE work_hours_change_batches SET synced_at=? WHERE batch_id=?',(stamp,batch['batch_id']))
                            unverified=set(_state.get('ledger_unverified_batches',[]))
                            if verified:unverified.discard(batch['batch_id'])
                            else:unverified.add(batch['batch_id'])
                            _state['ledger_unverified_batches']=sorted(unverified)
                            _save(db,'ledger_mirror_status',dict(_state,mirror_dir=cfg['backup_mirror_dir']))
            from backend.services.backup_service import validate_db_file
            for src in _pending_daily(cfg):
                if not validate_db_file(str(src)):raise ValueError('每日完整库完整性校验失败')
                expected=remote_call(atomic_put,src,root/'计划/每日',src.name,cancel=_stop.is_set)
                with tempfile.TemporaryDirectory() as folder:
                    checksum=Path(folder)/'checksum';checksum.write_text(expected,encoding='utf8')
                    remote_call(atomic_put,checksum,root/'计划/每日',src.name+'.sha256',cancel=_stop.is_set)
                remote_call(prune_daily,root/'计划/每日',cancel=_stop.is_set)
                date=src.name[len('scheduler_daily_'):-3]
                with database.get_db() as db:
                    check_cancel(_stop.is_set)
                    receipts=_setting(db,'ledger_mirror_daily_receipts',{})
                    receipts.setdefault(cfg['backup_mirror_dir'],{})[src.name]=expected
                    _save(db,'ledger_mirror_daily_receipts',receipts)
                    _save(db,'ledger_mirror_daily',dict(date=date,sha256=expected))
                _state.update(daily_synced_date=date)
            ledger_error=None
            if _state.get('error_code')=='ledger_not_exportable':
                first=(_state.get('ledger_issues') or [{}])[0]
                example='%s / %s / %s：%s'%(first.get('sheet','台账'),first.get('part_no',''),first.get('op_no',''),first.get('reason','请核查'))
                ledger_error='NAS 台账备份暂停：台账有 %s 行不符合导入规则（例如 %s），请在工时台账中补全或合并后自动恢复'%(_state.get('ledger_issue_count',0),example)
            if _state.get('error_code')=='ledger_file_in_use':
                ledger_error='NAS 上的 最新台账.xlsx（或 上一版台账.xlsx）正被其他程序打开（例如 Excel），关闭后会自动补齐；变化日志和每日完整库照常同步'
                _state.update(last_error=ledger_error,next_retry_at=now+60)
            else:
                _state.update(last_error=ledger_error,next_retry_at=None,failure_count=0)
        except MirrorCancelled:return status()
        except Exception as exc:
            from backend.services.backup_service import _safe_error
            count=_state.get('failure_count',0)+1
            delay=60 if share_unavailable else min(3600,30*2**min(count-1,7))
            _state.update(last_error='NAS 共享不可用或备份读取失败：'+_safe_error(exc),failure_count=count,next_retry_at=now+delay)
        if _stop.is_set():return status()
        with database.get_db() as db:
            _save(db,'ledger_mirror_status',dict(_state,mirror_dir=cfg['backup_mirror_dir']))
        return status()


def wake(reason='ledger'):_wake.set()


def _worker():
    while not _stop.is_set():
        try:sync_once(time.time())
        except Exception:pass
        _wake.wait(5);_wake.clear()


def start():
    global _worker_thread
    if not get_config().get('backup_mirror_dir'):return
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():return
        _stop.clear();_wake.set();_worker_thread=threading.Thread(target=_worker,name='ledger-mirror',daemon=True);_worker_thread.start()


def stop(timeout=10):
    global _worker_thread
    with _worker_lock:
        _stop.set();_wake.set()
        if _worker_thread:_worker_thread.join(timeout=timeout)
        if _worker_thread and _worker_thread.is_alive():raise RuntimeError('台账镜像任务尚未停止')
        _worker_thread=None
