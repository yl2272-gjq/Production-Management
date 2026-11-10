"""
机加车间排产看板 — 配置 API
提供配置读写、备份扫描、备份拉取接口。

兼容 Python 3.8 / 3.14
"""

import os
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.database import get_config, set_config, scan_backups, pull_latest
from backend.runtime_config import ConfigError, get_config as runtime_config, require_isolated_path

# ── 路由 ──────────────────────────────────────────────────
router = APIRouter(prefix="/api/config", tags=["config"])


# ── 请求模型 ──────────────────────────────────────────────
class ConfigUpdateIn(BaseModel):
    backup_source: Optional[str] = None
    auto_pull_time: Optional[str] = None
    card_source: Optional[str] = None
    plan_source: Optional[str] = None
    actual_source: Optional[str] = None


# ── 辅助函数 ──────────────────────────────────────────────
_TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _validate_time(time_str: str) -> bool:
    """验证 HH:MM 格式"""
    return bool(_TIME_PATTERN.match(time_str))


# ══════════════════════════════════════════════════════════
# API 端点
# ══════════════════════════════════════════════════════════

@router.get("")
def api_get_config() -> Dict[str, str]:
    """获取当前配置"""
    return get_config()


@router.put("")
def api_update_config(body: ConfigUpdateIn) -> Dict[str, Any]:
    """更新配置

    - backup_source: 备份源路径（UNC 网络路径或本地路径）
    - auto_pull_time: 每日自动拉取时间（HH:MM 格式）
    """
    # 时间格式验证
    if body.auto_pull_time is not None and not _validate_time(body.auto_pull_time):
        raise HTTPException(
            status_code=422,
            detail="auto_pull_time 格式错误，需要 HH:MM 格式，如 '08:00'",
        )

    # 路径验证：如果不为空，做基本格式检查（UNC路径或盘符路径）
    if body.backup_source:
        # 去除首尾空白
        src = body.backup_source.strip()
        body.backup_source = src
        # 检查是否至少包含一个路径分隔符，避免明显的错误输入
        if "\\" not in src and "/" not in src and ":" not in src:
            raise HTTPException(
                status_code=422,
                detail="备份源路径格式不正确，请输入有效的UNC路径（如 \\\\server\\share）或本地盘符路径（如 D:\\backup）",
            )

    # Empty string clears an override; fallback is runtime share_root.
    source_updates = {}
    for key in ("card_source", "plan_source", "actual_source", "backup_source", "auto_pull_time"):
        value = getattr(body, key)
        if value is not None:
            source_updates[key] = value.strip()
    try:
        runtime=runtime_config()
        for key,value in source_updates.items():
            if key.endswith('_source') and value:require_isolated_path(value,runtime)
    except ConfigError as exc:raise HTTPException(status_code=422,detail=str(exc))
    # 写入配置
    try:
        updated = set_config(source_updates)
    except ConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # 尝试重新调度定时任务
    _reschedule()

    return updated


@router.get("/backups")
def api_list_backups() -> Dict[str, Any]:
    """扫描备份源路径，返回文件列表"""
    config = get_config()
    source_path = config.get("backup_source", "")

    if not source_path:
        return {"ok": False, "error": "未配置备份源路径"}

    files = scan_backups(source_path)
    return {
        "ok": True,
        "source_path": source_path,
        "files": files,
        "count": len(files),
    }


@router.post("/pull")
def api_pull_latest() -> Dict[str, Any]:
    """手动拉取最新备份到本地 data/scheduler.db"""
    config = get_config()
    source_path = config.get("backup_source", "")

    if not source_path:
        raise HTTPException(
            status_code=400,
            detail="未配置备份源路径，请先在设置中配置",
        )

    result = pull_latest(source_path)

    if not result.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=result.get("error", "拉取失败"),
        )

    return result


# ══════════════════════════════════════════════════════════
# 调度器集成
# ══════════════════════════════════════════════════════════

_scheduler_ref: Optional[Any] = None


def set_scheduler(scheduler) -> None:
    """注册调度器引用，供配置变更时重新调度"""
    global _scheduler_ref
    _scheduler_ref = scheduler


def _reschedule():
    """Compatibility hook: collection scheduling is permanently disabled."""
    return None


def _scheduled_pull():
    return None
