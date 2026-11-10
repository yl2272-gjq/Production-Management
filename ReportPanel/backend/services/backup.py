"""共享盘热备份（每次报工/检验/撤销成功后后台执行，不阻塞响应）。

sqlite3 backup API 热备份 → 临时文件 → 完整性校验 → 原子 os.replace → 保留最近 30 份删旧。
全部失败只写 sync_log(ok=0)，绝不抛给报工流程（断网照常报工）。
"""

import os
import queue
import re
import sqlite3
import threading
import time
from datetime import datetime

import backend.database as database
from backend.services import sync as sync_service

KEEP_COUNT = 30
_daily_stop = threading.Event()
_daily_thread = None
_daily_lock = threading.Lock()
PREFIXES = {"report": "report", "qc": "report_quality"}
DAILY_RETRY_SECONDS = 60
DAILY_MAX_RETRY_SECONDS = 3600
_daily_status = {}


def daily_status():
    import json
    stored = database.get_setting('daily_backup_status')
    return dict(json.loads(stored) if stored else _daily_status)


def _daily_tick():
    import json
    global _daily_status
    try:
        status = daily_status()
        if time.time() < status.get('next_retry_at',0): return
        try:
            result = daily_backup()
        except Exception as exc:
            result = dict(ok=False,error=str(exc))
        if result['ok']:
            status.update(ok=True,last_error=None,failure_count=0,next_retry_at=0,
                last_success_at=datetime.now().isoformat(),path=result.get('path'))
        else:
            failures = status.get('failure_count',0)+1
            status.update(ok=False,last_error=result.get('error','日备份失败'),failure_count=failures,
                last_failure_at=datetime.now().isoformat(),
                next_retry_at=time.time()+min(DAILY_MAX_RETRY_SECONDS,DAILY_RETRY_SECONDS*2**min(failures-1,10)))
        _daily_status = status
        database.set_setting('daily_backup_status',json.dumps(status,ensure_ascii=False))
    except Exception as exc:
        _daily_status.update(ok=False,last_error=str(exc),next_retry_at=time.time()+DAILY_RETRY_SECONDS)

_queue = queue.Queue()
_busy = threading.Event()
_thread = None
_thread_lock = threading.Lock()


def enqueue_backup(kind):
    """报工/检验/撤销成功后调用：入队热备份（daemon 线程执行）。"""
    global _thread
    _queue.put(kind)
    with _thread_lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_worker, name="hot-backup", daemon=True)
            _thread.start()


def wait_idle(timeout=15.0):
    """等后台队列排空（测试用）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _queue.empty() and not _busy.is_set():
            return True
        time.sleep(0.02)
    return False


def _worker():
    while True:
        kind = _queue.get()
        try:
            _busy.set()
            try:
                _run_backup(kind)
            except Exception:
                pass  # _run_backup 内部已写日志；此处兜底吞掉，绝不让线程死掉
            finally:
                _busy.clear()
        finally:
            _queue.task_done()


def _run_backup(kind):
    """执行一次热备份：报工库 → path_report_output；检验库 → path_qc_output。"""
    setting_key = "path_report_output" if kind == "report" else "path_qc_output"
    out_dir = database.get_setting(setting_key) or ""
    if not out_dir:
        sync_service.add_sync_log(kind, "backup", "", True, "输出路径未配置，跳过")
        return
    prefix = PREFIXES[kind]
    tmp_path = os.path.join(out_dir, ".tmp_%s_backup.db" % prefix)
    try:
        os.makedirs(out_dir, exist_ok=True)  # 目标不可达/非法时抛异常
        src = sqlite3.connect(database.db_path(kind))
        try:
            dst = sqlite3.connect(tmp_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        database.verify_sqlite_file(tmp_path)
        base = "%s_%s.db" % (prefix, datetime.now().strftime("%Y-%m-%d_%H-%M-%S"))
        final_name = _unique_name(out_dir, base)
        os.replace(tmp_path, os.path.join(out_dir, final_name))
        _prune(out_dir, prefix)
        sync_service.add_sync_log(
            kind, "backup", os.path.join(out_dir, final_name), True, "热备份成功"
        )
    except Exception as e:
        if os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        sync_service.add_sync_log(kind, "backup", out_dir, False, "热备份失败: %s" % e)


def _unique_name(out_dir, base):
    """同名（同一秒内多次备份）时加 _2/_3 后缀。"""
    if not os.path.isfile(os.path.join(out_dir, base)):
        return base
    stem, ext = os.path.splitext(base)
    for i in range(2, 1000):
        candidate = "%s_%d%s" % (stem, i, ext)
        if not os.path.isfile(os.path.join(out_dir, candidate)):
            return candidate
    return base


def _prune(out_dir, prefix):
    """保留最近 KEEP_COUNT 份（文件名时间戳倒序），删旧。"""
    pattern = re.compile(r"^%s_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(_\d+)?\.db$" % prefix)
    try:
        names = [f for f in os.listdir(out_dir) if pattern.match(f)]
    except OSError:
        return
    # mtime 为主、文件名兜底：同秒多份时保证按创建先后保留（字符串序会误删 _20/_21 之类）
    names.sort(key=lambda f: (os.path.getmtime(os.path.join(out_dir, f)), f), reverse=True)
    for name in names[KEEP_COUNT:]:
        try:
            os.remove(os.path.join(out_dir, name))
        except OSError:
            pass


def daily_backup(date=None):
    """One complete package per Shanghai calendar day; only daily packages rotate."""
    from backend.runtime_config import get_config, require_isolated_path
    from backend.services.restore import create_recovery_package
    from datetime import timezone, timedelta
    with _daily_lock:
        cfg=get_config();root=require_isolated_path(cfg['backup_dir'],cfg)
        date=date or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',date): raise ValueError('无效日备份日期')
        datetime.strptime(date,'%Y-%m-%d')
        path=os.path.join(root,'daily-'+date+'.zip')
        try:
            if os.path.isfile(path): return dict(ok=True,unchanged=True,path=path)
            result=create_recovery_package(path)
            cleanup=rotate_recovery_backups()
            return dict(result,unchanged=False,cleanup=cleanup)
        except (ValueError,OSError,sqlite3.Error) as exc:
            return dict(ok=False,error=str(exc),path=path)


def rotate_recovery_backups():
    from backend.services.retention import rotate_backup_files
    from backend.services.restore import _read_package
    from backend.runtime_config import get_config,require_isolated_path
    import tempfile,json
    cfg=get_config();root=require_isolated_path(cfg['backup_dir'],cfg)
    def valid(path):
        try:
            with tempfile.TemporaryDirectory(dir=os.path.dirname(database.DATA_DIR),prefix='retention-check-') as folder:
                _read_package(path,os.path.join(folder,'unpack'))
            return True
        except (OSError,ValueError,sqlite3.Error):return False
    # Snapshot gate covers recovery activation and directory-switch journal.
    # It never blocks ordinary writes while validating/rotating historical ZIPs.
    with database.SNAPSHOT_LOCK:
        journal=database.DATA_DIR+'.restore-journal.json';protected=[]
        if os.path.isfile(journal):
            protected.append(json.loads(open(journal,encoding='utf8').read())['safety_backup'])
        daily=rotate_backup_files(root,r'daily-\d{4}-\d{2}-\d{2}\.zip',keep=cfg.get('daily_backup_keep',KEEP_COUNT),validate=valid,protected=protected,grace_hours=0,apply=True)
        safety=rotate_backup_files(root,r'before-restore-[0-9a-f]{32}\.zip',keep=cfg.get('safety_backup_keep',20),validate=valid,protected=protected,apply=True)
    status=dict(daily=daily,safety=safety)
    database.set_setting('recovery_retention_status',json.dumps(status,ensure_ascii=False))
    return status


def _daily_worker():
    while not _daily_stop.is_set():
        _daily_tick()
        _daily_stop.wait(60)


def start_daily():
    global _daily_thread
    if _daily_thread and _daily_thread.is_alive(): return
    _daily_stop.clear()
    _daily_thread=threading.Thread(target=_daily_worker,name='daily-recovery',daemon=True)
    _daily_thread.start()


def stop_daily():
    global _daily_thread
    _daily_stop.set()
    if _daily_thread: _daily_thread.join(timeout=10)
    if _daily_thread and _daily_thread.is_alive(): raise RuntimeError('日备份尚未停止')
    _daily_thread=None
