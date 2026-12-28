"""
Database backup and restore service.
Uses sqlite3.Connection.backup() for online hot backup with WAL mode.
"""

from __future__ import annotations

import os
import sqlite3
import time
import json
import re
from datetime import datetime,timezone,timedelta
from typing import Optional

from backend.database import DB_PATH, get_config, set_config, serialized, activate_copy,activation_lock
from backend.services.migrations import readonly_connection, backup_database
from backend.runtime_config import get_config as get_runtime_config, require_isolated_path

BACKUP_FILENAME_PREFIX = "scheduler"
BACKUP_FILENAME_PATTERN = f"{BACKUP_FILENAME_PREFIX}_"
_runtime_errors = {}


def _runtime_binding():
    from backend import database
    with database.read_db() as con:
        epoch=con.execute('SELECT epoch FROM query_revision WHERE singleton=1').fetchone()[0]
    return (os.path.normcase(os.path.realpath(database.DB_PATH)), get_runtime_config()['publisher_instance_id'], epoch)


def _write_status(stage, values):
    """Short config operations; failed writes remain visible in this epoch."""
    binding=_runtime_binding()
    try:
        for key,value in values.items():set_config(key,value)
    except Exception as exc:
        _runtime_errors[stage]=dict(binding=binding,error=_safe_error(exc),at=datetime.now(timezone(timedelta(hours=8))).isoformat())
        _backup_log('备份状态写入失败',exc)
        return False
    else:
        _runtime_errors.pop(stage,None)
        return True


def _safe_error(value):
    text=str(value).replace('\r',' ').replace('\n',' ')
    text=re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/\s]*@',r'\1[已隐藏]@',text)
    text=re.sub(r'(?i)\bBearer\s+\S+','Bearer [已隐藏]',text)
    return re.sub(r'(?i)(?:token|password|passwd|secret|authorization|api[_-]?key|username|account|账号|密码|令牌)[\x22\x27]?\s*[=:：].*','凭据=[已隐藏]',text)[:2000]


def _backup_failed(exc):
    _backup_log('主备份失败',exc)
    _write_status('primary',dict(backup_error=_safe_error(exc),backup_last_failure_at=datetime.now(timezone(timedelta(hours=8))).isoformat()))


def _cleanup_status(key,report):
    report=dict(report,errors=[_safe_error(e) for e in report.get('errors',[])],checked_at=datetime.now(timezone(timedelta(hours=8))).isoformat())
    set_config(key,json.dumps(report,ensure_ascii=False))
    for error in report['errors']:_backup_log(key+' 清理失败',error)


def _backup_log(phase,error):
    import logging
    from logging.handlers import RotatingFileHandler
    message=phase+': '+_safe_error(error)
    if logging.getLogger().handlers:logging.getLogger('cnc.backup').error(message)
    try:
        from pathlib import Path
        folder=Path(get_runtime_config()['data_dir'])/'logs';folder.mkdir(parents=True,exist_ok=True)
        handler=RotatingFileHandler(folder/'backup.log',maxBytes=1024*1024,backupCount=3,encoding='utf8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
        try:handler.emit(logging.LogRecord('backup',logging.ERROR,__file__,0,message,(),None))
        finally:handler.close()
    except OSError:
        import sys
        print(message,file=sys.stderr,flush=True)


def _read_cleanup(key):
    try:
        report=json.loads(get_config(key) or '{}')
        if not isinstance(report,dict) or not isinstance(report.get('errors',[]),list):raise ValueError('清理状态格式无效')
        return dict(report,errors=[_safe_error(e) for e in report.get('errors',[])])
    except (ValueError,TypeError):return dict(errors=['清理状态记录损坏，请核查日志'])


def get_backup_dir() -> str:
    """Read backup directory from config table."""
    runtime = get_runtime_config() if 'CNC_CONFIG' in os.environ else None
    if runtime:
        return runtime['backup_dir']
    val = get_config("backup_dir")
    return val or ""


def set_backup_dir(path: str):
    """Write backup directory to config table."""
    runtime = get_runtime_config() if 'CNC_CONFIG' in os.environ else None
    if runtime:
        require_isolated_path(path, runtime)
        if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(runtime['backup_dir'])):
            return
        raise ValueError('备份目录由 CNC_CONFIG 固定')
    set_config("backup_dir", path)


def get_max_keep() -> int:
    """Read max_keep from config table."""
    val = get_config("max_keep")
    try:
        return max(1,int(val)) if val else 30
    except (ValueError, TypeError):
        return 30


def validate_db_file(path: str) -> bool:
    """Check whether a file is a valid SQLite database."""
    if not os.path.isfile(path):
        return False
    try:
        from contextlib import closing
        with closing(readonly_connection(path)) as conn:
            return conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
    except (sqlite3.Error, ValueError, OSError):
        return False


def create_backup(daily_date=None) -> Optional[dict]:
    with activation_lock():
        try:
            result=_create_backup(daily_date)
            if result is not None and not _write_status('primary',dict(backup_error='')):
                raise RuntimeError('备份状态未能写入，请核查本地数据库和存储')
            return result
        except Exception as exc:
            _backup_failed(exc)
            raise

def _create_backup(daily_date=None) -> Optional[dict]:
    """
    Use sqlite3.Connection.backup() for online hot backup.
    Returns backup info dict, or None if backup_dir is not configured.
    """
    backup_dir = get_backup_dir()
    if not backup_dir:
        return None

    os.makedirs(backup_dir, exist_ok=True)

    from uuid import uuid4
    if daily_date:
        import re
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',daily_date):raise ValueError('无效日备份日期')
        datetime.strptime(daily_date,'%Y-%m-%d')
        filename=f'{BACKUP_FILENAME_PREFIX}_daily_{daily_date}.db'
    else:filename=f"{BACKUP_FILENAME_PREFIX}_manual_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}_{uuid4().hex[:8]}.db"
    dest_path = os.path.join(backup_dir, filename)
    if daily_date and os.path.exists(dest_path):
        if not validate_db_file(dest_path):raise ValueError('当天日备份损坏，保留文件并停止轮换')
        return dict(filename=filename,path=dest_path,size=os.path.getsize(dest_path),unchanged=True)

    backup_database(DB_PATH, dest_path, live_source=True)

    # Update last backup time in config
    set_config("last_backup_at", datetime.now().strftime("%Y-%m-%dT%H-%M-%S"))
    set_config("last_backup_file", filename)

    size = os.path.getsize(dest_path)
    return {
        "filename": filename,
        "path": dest_path,
        "size": size,
        "size_display": _format_size(size),
        "created_at": datetime.fromtimestamp(os.path.getmtime(dest_path)).isoformat(),
    }


def list_backups(*, strict=False) -> list[dict]:
    """
    Scan backup directory, return file list sorted by time descending.
    Only includes files matching the backup naming pattern that are valid SQLite.
    """
    backup_dir = get_backup_dir()
    if not backup_dir:
        return []
    if not os.path.isdir(backup_dir):
        if strict:raise OSError('备份目录不可读取，请核查存储与权限')
        return []

    backups = []
    try:
        for entry in os.scandir(backup_dir):
            if not entry.is_file():
                continue
            if not entry.name.startswith(BACKUP_FILENAME_PATTERN):
                continue
            if not entry.name.endswith(".db"):
                continue
            # Quick check: skip files that aren't valid SQLite
            if not validate_db_file(entry.path):
                continue
            stat = entry.stat()
            backups.append({
                "filename": entry.name,
                "path": entry.path,
                "size": stat.st_size,
                "size_display": _format_size(stat.st_size),
                "created_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })
    except OSError:
        if strict:raise
        return []

    # Sort by filename descending (which embeds timestamp), newest first
    backups.sort(key=lambda b: b["filename"], reverse=True)
    return backups


def _backup_path(filename, *, require_backup_name=False):
    backup_dir = get_backup_dir()
    if not backup_dir:
        raise ValueError('未配置备份目录')
    if not filename or os.path.basename(filename) != filename or filename in ('.','..'):
        raise ValueError('非法的文件名')
    if require_backup_name and (not filename.startswith(BACKUP_FILENAME_PATTERN) or not filename.endswith('.db')):
        raise ValueError('非法的备份文件名')
    root = os.path.realpath(backup_dir)
    path = os.path.realpath(os.path.join(root, filename))
    if os.path.commonpath((root, path)) != root or path == root:
        raise ValueError('非法的文件名')
    runtime = get_runtime_config() if 'CNC_CONFIG' in os.environ else None
    if runtime:
        require_isolated_path(path, runtime)
    return path


def restore_validated(package_path: str) -> dict:
    """Restore a full SQLite backup after successful copy migration and validation."""
    try:
        report, safety = activate_copy(package_path, get_backup_dir())
        return {'ok': True,
                'message': '已完成副本迁移校验并恢复数据库',
                'safety_backup': os.path.basename(str(safety)) if safety else None,
                **report}
    except (sqlite3.Error, ValueError, OSError) as exc:
        return {'ok': False, 'error': '恢复失败，当前数据库保留: %s' % exc}


def restore_backup(filename: str) -> dict:
    try:
        path = _backup_path(filename)
    except (ValueError, OSError) as exc:
        return {'ok': False, 'error': str(exc)}
    return restore_validated(path)


def delete_backup(filename: str) -> dict:
    with activation_lock():return _delete_backup(filename)


def _delete_backup(filename: str) -> dict:
    """
    Delete a specific backup file.
    """
    try:
        backup_path = _backup_path(filename, require_backup_name=True)
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}

    if not os.path.isfile(backup_path):
        return {"ok": False, "error": f"备份文件不存在: {filename}"}

    try:
        os.remove(backup_path)
        return {"ok": True, "message": f"已删除 {filename}"}
    except OSError as e:
        return {"ok": False, "error": f"删除失败: {e}"}


def cleanup_old_backups() -> Optional[int]:
    with activation_lock():
        try:
            result=_cleanup_old_backups()
            if result is not None:_write_status('cleanup',dict(backup_cleanup_runtime_error=''))
            return result
        except Exception as exc:
            _backup_log('备份清理未完成',exc)
            _write_status('cleanup',dict(backup_cleanup_runtime_error=_safe_error(exc)))
            raise

def _cleanup_old_backups() -> Optional[int]:
    """
    Keep the most recent max_keep backups, delete older ones.
    Returns the number of deleted files, or None if backup_dir is not configured.
    """
    backup_dir = get_backup_dir()
    if not backup_dir or not os.path.isdir(backup_dir):
        return None

    max_keep = get_max_keep()
    files=list_backups(strict=True)
    # Legacy timestamp packages lack type metadata: retain as their own bucket.
    backups = [b for b in files if not b['filename'].startswith(('scheduler_restore_backup_','scheduler_daily_','scheduler_manual_'))]

    deleted = 0
    errors=[]
    daily=[b for b in files if b['filename'].startswith('scheduler_daily_')]
    pending=mirror_pending_daily()
    for b in backups[max_keep:]+daily[max_keep:]:
        if b['filename'] in pending:continue
        try:
            os.remove(b["path"])
            deleted += 1
        except OSError as exc:
            errors.append(_safe_error(exc))
    set_config('backup_cleanup_error','；'.join(errors))
    _cleanup_status('daily_legacy_retention_status',dict(deleted=deleted,errors=errors))

    from backend.services.retention import rotate_backup_files
    runtime=get_runtime_config()
    report=rotate_backup_files(backup_dir,r'scheduler_restore_backup_.*\.db',keep=runtime.get('safety_backup_keep',20),validate=validate_db_file,apply=True)
    _cleanup_status('safety_retention_status',report)
    manual=rotate_backup_files(backup_dir,r'scheduler_manual_.*\.db',keep=runtime.get('manual_backup_keep',20),validate=validate_db_file,apply=True)
    _cleanup_status('manual_retention_status',manual)
    return deleted


def get_backup_status() -> dict:
    """
    Return backup status: last backup time, file count, config.
    """
    backup_dir = get_backup_dir()
    max_keep = get_max_keep()

    files = list_backups()

    last_at = get_config("last_backup_at") or ""
    last_file = get_config("last_backup_file") or ""
    binding=_runtime_binding()
    runtime_errors=_runtime_errors.copy()
    errors=[value for value in runtime_errors.values() if value['binding']==binding]

    return {
        "backup_dir": backup_dir,
        "max_keep": max_keep,
        "auto_backup_enabled": bool(backup_dir),
        "last_backup_at": last_at,
        "last_backup_file": last_file,
        "file_count": len(files),
        "runtime_error": '；'.join(value['error'] for value in errors) or None,
        "runtime_error_stages": [stage for stage,value in runtime_errors.items() if value['binding']==binding],
        "runtime_last_failure_at": max((value['at'] for value in errors),default=None),
        "cleanup_error": _safe_error(get_config('backup_cleanup_error')) if get_config('backup_cleanup_error') else None,
        "backup_error": _safe_error(get_config('backup_error')) if get_config('backup_error') else None,
        "backup_last_failure_at": get_config('backup_last_failure_at') or None,
        "cleanup_status": {name:_read_cleanup(key) for name,key in (
            ('daily_legacy','daily_legacy_retention_status'),('safety','safety_retention_status'),('manual','manual_retention_status'))},
        "cleanup_runtime_error": _safe_error(get_config('backup_cleanup_runtime_error')) if get_config('backup_cleanup_runtime_error') else None,
    }


def _format_size(size_bytes: int) -> str:
    """Format file size in human-readable form."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def daily_backup():
    """
    Entry point for the scheduled job: create backup, then cleanup old ones.
    Silently skip if backup_dir is not configured.
    """
    backup_dir = get_backup_dir()
    if not backup_dir:
        return  # Silent skip

    try:
        result=create_backup(daily_date=datetime.now(timezone(timedelta(hours=8))).date().isoformat())
        if result and validate_db_file(result['path']):
            from backend.services import ledger_mirror
            ledger_mirror.wake('daily')
    except Exception as exc:
        return  # Failed backups must never retire the last valid restore point.

    try:
        cleanup_old_backups()
    except Exception as exc:
        pass  # cleanup_old_backups recorded the stage and process fallback.


def mirror_pending_daily():
    cfg=get_runtime_config()
    if not cfg.get('backup_mirror_dir'):return set()
    from backend.services.ledger_mirror import _pending_daily
    return {p.name for p in _pending_daily(cfg)}

