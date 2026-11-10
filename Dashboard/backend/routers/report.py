"""
机加车间排产看板 — 报工数据 API（Task 3 新增路由，只做加法）

提供：
- 交检/检验数据源路径配置（独立存储，见 backend.report_data）
- 手动拉取交检库 + 检验库（各自校验、原子替换，任一失败不影响另一库）
- 看板报工汇总接口（生产进度/交检数/合格数/检验状态数据源）
- 报工数据定时拉取（与排产备份定时任务同时间，独立调度）

排产备份的配置与拉取仍走既有 /api/config 接口，本路由不修改其行为。

兼容 Python 3.8 / 3.14
"""

from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.database import get_config
from backend.runtime_config import ConfigError
from backend.report_data import (
    KIND_QUALITY,
    KIND_REPORT,
    build_summary,
    get_report_config,
    pull_report_latest,
    set_report_config,
)

router = APIRouter(prefix="/api/report", tags=["report"])


# ── 请求模型 ──────────────────────────────────────────────
class ReportConfigIn(BaseModel):
    report_source: str = ""
    qc_source: str = ""


# ── 辅助函数 ──────────────────────────────────────────────
def _validate_path(path: str, field_label: str) -> str:
    """路径基本格式检查（UNC 路径或盘符路径），返回去除首尾空白后的路径。"""
    src = path.strip()
    if "\\" not in src and "/" not in src and ":" not in src:
        raise HTTPException(
            status_code=422,
            detail="{}格式不正确，请输入有效的UNC路径（如 \\\\server\\share）或本地盘符路径（如 D:\\report）".format(field_label),
        )
    return src


# ══════════════════════════════════════════════════════════
# API 端点
# ══════════════════════════════════════════════════════════

@router.get("/config")
def api_get_report_config() -> Dict[str, str]:
    """获取报工数据源配置（交检/检验路径与最近拉取记录）"""
    return get_report_config()


@router.put("/config")
def api_update_report_config(body: ReportConfigIn) -> Dict[str, Any]:
    """更新报工数据源配置

    - report_source: 交检数据源路径（UNC 网络路径或本地路径）
    - qc_source: 检验数据源路径（UNC 网络路径或本地路径）
    """
    updates: Dict[str, str] = {}
    if body.report_source:
        updates["report_source"] = _validate_path(body.report_source, "交检数据源路径")
    if body.qc_source:
        updates["qc_source"] = _validate_path(body.qc_source, "检验数据源路径")

    try:updated = set_report_config(updates)
    except ConfigError as exc:raise HTTPException(status_code=422,detail=str(exc))

    # 报工定时拉取跟随自动拉取时间（与排产定时任务同时间）
    _reschedule_report_job()

    return updated


@router.post("/pull")
def api_pull_report() -> Dict[str, Any]:
    """手动拉取交检库 + 检验库到本地副本。

    两库各自校验、原子替换，任一失败不影响另一库、失败保留旧数据。
    （排产备份拉取仍走既有 /api/config/pull；前端手动拉取时两个接口依次调用。）
    """
    cfg = get_report_config()
    report_src = cfg.get("report_source", "")
    quality_src = cfg.get("qc_source", "")

    results: Dict[str, Any] = {
        "report": (
            pull_report_latest(report_src, KIND_REPORT)
            if report_src
            else {"ok": False, "error": "未配置交检数据源路径"}
        ),
        "quality": (
            pull_report_latest(quality_src, KIND_QUALITY)
            if quality_src
            else {"ok": False, "error": "未配置检验数据源路径"}
        ),
    }
    results["ok"] = bool(
        results["report"].get("ok") and results["quality"].get("ok")
    )
    results["pulled_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return results


@router.get("/summary")
def api_report_summary() -> Dict[str, Any]:
    """看板报工汇总：交检/检验拉取状态 + 每任务每工序的交检数/合格数/已检数/流程卡判定"""
    from backend.source_cache import default_cache, CacheError
    try: return default_cache(validate_sources=False).summary()
    except CacheError as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc

@router.get('/legacy-summary')
def api_legacy_summary():
    from backend.database import get_db_path
    from backend.report_data import get_report_db_path
    return build_summary(get_db_path(), get_report_db_path(KIND_REPORT), get_report_db_path(KIND_QUALITY))


# Compatibility hooks are inert; old configured times cannot collect data.
_report_scheduler = None


def _scheduled_report_pull():
    return None


def _reschedule_report_job():
    return None


def _setup_report_scheduler():
    return None


def _on_startup():
    return None
