"""
Database backup API routes.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
import errno
import sqlite3

from backend.services.backup_service import (
    get_backup_dir,
    set_backup_dir,
    get_max_keep,
    create_backup,
    list_backups,
    restore_backup,
    delete_backup,
    get_backup_status,
)

router = APIRouter(prefix="/api/backup", tags=["backup"])


@router.get('/mirror-status')
def backup_mirror_status():
    from backend.services.ledger_mirror import status
    return status()


class RestoreIn(BaseModel):
    filename: str


class BackupConfigIn(BaseModel):
    backup_dir: str


@router.get("/list")
def backup_list():
    """Return backup list, backup directory, count, and max_keep."""
    backup_dir = get_backup_dir()
    max_keep = get_max_keep()
    backups = list_backups()

    return {
        "backups": backups,
        "backup_dir": backup_dir,
        "count": len(backups),
        "max_keep": max_keep,
    }


@router.post("/create")
def backup_create():
    """Manually trigger a backup."""
    if not get_backup_dir():
        raise HTTPException(status_code=400, detail="未配置备份目录，请先设置备份路径")
    try:
        result = create_backup()
    except PermissionError:
        raise HTTPException(status_code=400, detail='备份失败：目录无写入权限或文件被占用，请核查备份目录权限、关闭占用程序后重试') from None
    except OSError as exc:
        message=('备份失败：磁盘空间不足，请核查备份盘和临时目录可用空间，保留现有有效备份后重试'
                 if exc.errno==errno.ENOSPC else '备份失败：存储路径不可用，请核查备份目录、磁盘连接和可用空间后重试')
        raise HTTPException(status_code=400, detail=message) from None
    except sqlite3.Error:
        raise HTTPException(status_code=400, detail='备份失败：数据库读取或状态写入失败，请停止重复操作，核查占用及存储；怀疑损坏先保全DB/WAL/SHM再按恢复手册处理') from None
    except ValueError:
        raise HTTPException(status_code=400, detail='备份校验失败：请保留现有文件，核查备份日志和有效恢复点后重试') from None
    except Exception:
        # create_backup records a sanitized failure and epoch-bound fallback.
        # Keep unknown server errors classified as 5xx without exposing details.
        raise HTTPException(status_code=500, detail='备份未完成：请保留现有备份，联系维护人员核查备份状态和本机日志后重试') from None
    if result is None:
        raise HTTPException(status_code=400, detail="未配置备份目录，请先设置备份路径")
    return {"ok": True, **result, "message": "备份成功"}


@router.post("/restore")
def backup_restore(body: RestoreIn):
    """Restore database from a backup file. Backs up current DB first."""
    result = restore_backup(body.filename)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "恢复失败"))
    return result


@router.delete("/{filename}")
def backup_delete(filename: str):
    """Delete a specific backup file."""
    result = delete_backup(filename)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "删除失败"))
    return result


@router.put("/config")
def backup_config_put(body: BackupConfigIn):
    """Update backup directory configuration."""
    try:
        set_backup_dir(body.backup_dir)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {
        "ok": True,
        "backup_dir": body.backup_dir,
        "message": "备份目录已更新",
    }


@router.get("/config")
def backup_config_get():
    """Return current backup configuration."""
    return get_backup_status()
