"""
机加车间排产看板 — 看板 API
提供第一层概览和第二层工序明细接口。

兼容 Python 3.8 / 3.14
"""

import math
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query

from backend.database import get_db

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

# ── 排序优先级 ────────────────────────────────────────────
_STATUS_PRIORITY = {"none": 0, "partial": 1, "full": 2}


# ══════════════════════════════════════════════════════════
# 辅助计算函数
# ══════════════════════════════════════════════════════════

def _compute_status(total_ops: int, scheduled_ops: int) -> str:
    """根据工序总数和已排产数，计算任务状态"""
    if total_ops == 0:
        return "none"
    if scheduled_ops == total_ops:
        return "full"
    if scheduled_ops > 0:
        return "partial"
    return "none"


def _parse_time(time_str: Optional[str]) -> Optional[datetime]:
    """解析 'YYYY-MM-DD HH:MM' 格式的时间字符串"""
    if time_str is None:
        return None
    try:
        return datetime.strptime(time_str, "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return None


def _compute_op_status(start_time: Optional[str], end_time: Optional[str]) -> List[str]:
    """计算工序相对今天的运行状态

    返回: 状态标签列表，如 ["正在加工", "今天下机"]；无特殊状态返回空列表
    """
    if start_time is None or end_time is None:
        return []

    start_dt = _parse_time(start_time)
    end_dt = _parse_time(end_time)
    if start_dt is None or end_dt is None:
        return []

    today = datetime.now().date()
    now = datetime.now()

    statuses: List[str] = []

    if start_dt.date() == today:
        statuses.append("今天上机")

    if start_dt <= now <= end_dt:
        statuses.append("正在加工")

    if end_dt.date() == today:
        statuses.append("今天下机")

    return statuses


def _compute_daily_output(
    start_time: Optional[str],
    end_time: Optional[str],
    process_time: Optional[float],
    setup_time: Optional[float],
    parts_per_fixture: Optional[int],
) -> str:
    """计算日产出字符串

    规则：
    a) end_time 为 null → "未排产"
    b) end_time 和 start_time 同一天 → "当天完成"
    c) end_time 日期 = start_time 日期 + 1 天 → "次日完成"
    d) 相隔 > 1 天 → 计算日产能，格式 "XX件/天"
    """
    # 未排产
    if end_time is None:
        return "未排产"

    start_dt = _parse_time(start_time)
    end_dt = _parse_time(end_time)

    if start_dt is None or end_dt is None:
        return "未排产"

    start_date = start_dt.date()
    end_date = end_dt.date()

    if end_date == start_date:
        return "当天完成"

    if end_date == start_date + timedelta(days=1):
        return "次日完成"

    # 相隔 > 1 天：计算最大日产能
    unit_time = (process_time or 0.0) + (setup_time or 0.0)
    if unit_time <= 0:
        return "—"

    parts = parts_per_fixture or 1
    capacity_per_minute = parts / unit_time
    daily_capacity = math.floor(capacity_per_minute * 21 * 60)
    return "{}件/天".format(daily_capacity)


# ══════════════════════════════════════════════════════════
# GET /api/dashboard/overview — 第一层概览
# ══════════════════════════════════════════════════════════

@router.get("/overview")
def api_overview(
    search: Optional[str] = None,
    status: Optional[str] = Query(None, pattern="^(full|partial|none)$"),
) -> List[Dict[str, Any]]:
    """获取所有任务的概览数据

    查询参数：
    - search: 模糊搜索任务号、图号、零件名
    - status: 筛选状态 (full | partial | none)
    """
    with get_db() as conn:
        # ── 构建 SQL ────────────────────────────────────
        where_clauses: List[str] = []
        params: List[Any] = []

        if search:
            keyword = "%{}%".format(search)
            where_clauses.append(
                "(t.task_no LIKE ? OR t.drawing_no LIKE ? OR t.part_name LIKE ?)"
            )
            params.extend([keyword, keyword, keyword])

        where_sql = ""
        if where_clauses:
            where_sql = "WHERE " + " AND ".join(where_clauses)

        sql = (
            "SELECT t.id, t.task_no, t.drawing_no, t.part_name, t.quantity, t.deadline,"
            "       o.id AS op_id, o.end_time, o.start_time, o.op_content"
            " FROM tasks t"
            " LEFT JOIN operations o ON o.task_id = t.id"
            " {}"
            " ORDER BY t.id"
        ).format(where_sql)

        rows = conn.execute(sql, params).fetchall()

    # ── Python 聚合 ─────────────────────────────────────
    tasks_map: Dict[int, Dict[str, Any]] = {}

    for row in rows:
        tid = row["id"]
        if tid not in tasks_map:
            tasks_map[tid] = {
                "task_id": tid,
                "task_no": row["task_no"],
                "drawing_no": row["drawing_no"],
                "part_name": row["part_name"],
                "quantity": row["quantity"],
                "deadline": row["deadline"],
                "total_ops": 0,
                "scheduled_ops": 0,
                "end_times": [],  # 临时用，后续计算
                "op_triplets": [],  # (start_time, end_time, op_content)
            }

        task = tasks_map[tid]
        if row["op_id"] is not None:
            task["total_ops"] += 1
            if row["end_time"] is not None:
                task["scheduled_ops"] += 1
                task["end_times"].append(row["end_time"])
            task["op_triplets"].append((row["start_time"], row["end_time"], row["op_content"]))

    # ── 计算派生字段 ────────────────────────────────────
    result: List[Dict[str, Any]] = []
    for task in tasks_map.values():
        total = task["total_ops"]
        scheduled = task["scheduled_ops"]
        unscheduled = total - scheduled
        st = _compute_status(total, scheduled)

        # completion_time + highlight
        end_times = task.pop("end_times")
        if st == "full":
            completion_time = max(end_times) if end_times else None
            highlight = False
        elif st == "partial":
            completion_time = max(end_times)
            highlight = True
        else:  # none
            completion_time = None
            highlight = True

        task.pop("end_times", None)
        task["unscheduled_ops"] = unscheduled
        task["status"] = st
        task["completion_time"] = completion_time
        task["highlight"] = highlight

        # ── 计算今日状态 ─────────────────────────────────
        today_start_ops: List[str] = []
        today_processing_ops: List[str] = []
        today_end_ops: List[str] = []

        for st_time, et_time, content in task.pop("op_triplets"):
            statuses = _compute_op_status(st_time, et_time)
            if content:
                if "今天上机" in statuses:
                    today_start_ops.append(content)
                if "正在加工" in statuses:
                    today_processing_ops.append(content)
                if "今天下机" in statuses:
                    today_end_ops.append(content)

        task["today_start_ops"] = today_start_ops
        task["today_processing_ops"] = today_processing_ops
        task["today_end_ops"] = today_end_ops
        task["any_today_status"] = bool(today_start_ops or today_processing_ops or today_end_ops)

        result.append(task)

    # ── 按 status 筛选 ──────────────────────────────────
    if status:
        result = [t for t in result if t["status"] == status]

    # ── 排序：status 优先级 (none > partial > full)，同状态按 deadline 升序 ──
    result.sort(
        key=lambda t: (
            _STATUS_PRIORITY.get(t["status"], 99),
            t["deadline"] if t["deadline"] else "9999-99-99",
        )
    )

    return result


# ══════════════════════════════════════════════════════════
# GET /api/dashboard/task/{task_id} — 第二层工序明细
# ══════════════════════════════════════════════════════════

@router.get("/task/{task_id}")
def api_task_detail(task_id: int) -> Dict[str, Any]:
    """获取单个任务的基本信息和工序明细列表"""
    with get_db() as conn:
        # ── 查询任务 ────────────────────────────────────
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()

        if task_row is None:
            raise HTTPException(status_code=404, detail="任务不存在: id={}".format(task_id))

        # ── 查询工序 ────────────────────────────────────
        op_rows = conn.execute(
            "SELECT * FROM operations WHERE task_id = ? ORDER BY sort_order, op_no",
            (task_id,),
        ).fetchall()

    # ── 构建 operations 列表 ────────────────────────────
    operations: List[Dict[str, Any]] = []
    for op in op_rows:
        daily_output = _compute_daily_output(
            start_time=op["start_time"],
            end_time=op["end_time"],
            process_time=op["process_time"],
            setup_time=op["setup_time"],
            parts_per_fixture=op["parts_per_fixture"],
        )

        op_status = _compute_op_status(op["start_time"], op["end_time"])

        # 未排产工序中 machine_no 为 null 时显示 "--"
        machine_no = op["machine_no"]
        if machine_no is None and op["end_time"] is None:
            machine_no = "--"

        operations.append({
            "id": op["id"],
            "op_no": op["op_no"],
            "op_content": op["op_content"],
            "op_status": op_status,
            "work_type": op["work_type"],
            "machine_no": machine_no,
            "start_time": op["start_time"],
            "end_time": op["end_time"],
            "quantity": op["quantity"],
            "total_time": op["total_time"],
            "prep_time": op["prep_time"],
            "process_time": op["process_time"],
            "setup_time": op["setup_time"],
            "parts_per_fixture": op["parts_per_fixture"],
            "daily_output": daily_output,
        })

    return {
        "task_id": task_row["id"],
        "task_no": task_row["task_no"],
        "drawing_no": task_row["drawing_no"],
        "part_name": task_row["part_name"],
        "quantity": task_row["quantity"],
        "deadline": task_row["deadline"],
        "operations": operations,
    }


# ══════════════════════════════════════════════════════════
# GET /api/dashboard/machine-plan — 上机计划
# ══════════════════════════════════════════════════════════

@router.get("/machine-plan")
def api_machine_plan() -> Dict[str, Any]:
    """获取上机计划数据：前2天 + 今天 + 后5天，共8天

    返回按日期分组的工序卡片数据，同时返回休息日信息。
    日期计算使用系统本地时间，避免 SQLite 的 date('now') 返回 UTC。
    """
    today = datetime.now().date()
    start_date = today - timedelta(days=2)
    end_date = today + timedelta(days=5)

    start_str = start_date.isoformat()
    end_str = end_date.isoformat()

    with get_db() as conn:
        # ── 查询工序 ────────────────────────────────────
        op_rows = conn.execute(
            "SELECT o.start_time, o.end_time, o.op_no, o.op_content,"
            "       o.machine_no, o.work_type,"
            "       t.task_no, t.drawing_no, t.part_name, t.quantity"
            " FROM operations o"
            " JOIN tasks t ON o.task_id = t.id"
            " WHERE o.start_time IS NOT NULL"
            "   AND date(o.start_time) BETWEEN ? AND ?"
            " ORDER BY date(o.start_time), o.start_time, t.id",
            (start_str, end_str),
        ).fetchall()

        # ── 查询休息日 ──────────────────────────────────
        rest_rows = conn.execute(
            "SELECT date, label FROM rest_days WHERE date BETWEEN ? AND ?",
            (start_str, end_str),
        ).fetchall()

    # ── 构造 date_range ─────────────────────────────────
    date_range: List[str] = []
    d = start_date
    while d <= end_date:
        date_range.append(d.isoformat())
        d += timedelta(days=1)

    # ── 构造 rest_days dict ────────────────────────────
    rest_days: Dict[str, str] = {}
    for row in rest_rows:
        rest_days[row["date"]] = row["label"]

    # ── 按日期分组 ──────────────────────────────────────
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for date_str in date_range:
        groups[date_str] = []

    for row in op_rows:
        # 提取 start_time 的日期部分
        date_part = row["start_time"][:10] if row["start_time"] else None
        if date_part and date_part in groups:
            groups[date_part].append({
                "task_no": row["task_no"],
                "drawing_no": row["drawing_no"],
                "part_name": row["part_name"],
                "quantity": row["quantity"],
                "op_no": row["op_no"],
                "op_content": row["op_content"],
                "machine_no": row["machine_no"],
                "work_type": row["work_type"],
                "start_time": row["start_time"],
                "end_time": row["end_time"],
            })

    return {
        "date_range": date_range,
        "today": today.isoformat(),
        "rest_days": rest_days,
        "groups": groups,
    }
