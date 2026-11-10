"""
Time calculation service for CNC scheduling.

Handles 21-hour working day rules, start-time auto-calculation,
quantity splitting, and datetime parsing/formatting.
"""

import os
import math
import sqlite3
from datetime import datetime, timedelta
from typing import List, Optional, Set

WORKING_HOURS_PER_DAY = 21
WORKING_MINUTES_PER_DAY = WORKING_HOURS_PER_DAY * 60  # 1260

# Rest day cache (lazy-loaded from SQLite)
_rest_days_cache: Optional[Set[str]] = None


def _load_rest_days() -> Set[str]:
    """从 SQLite 加载全部休息日日期字符串集合。"""
    from backend.database import DB_PATH, get_db
    days = set()
    try:
        if os.path.exists(DB_PATH):
            with get_db() as conn:
                rows = conn.execute("SELECT date FROM rest_days").fetchall()
                days = {r[0] for r in rows}
    except Exception:
        pass
    return days


def _get_rest_days() -> Set[str]:
    """懒加载休息日缓存。"""
    global _rest_days_cache
    from backend.database import DATABASE_LOCK
    with DATABASE_LOCK:
        if _rest_days_cache is None:
            _rest_days_cache = _load_rest_days()
        return _rest_days_cache


def invalidate_rest_days_cache():
    """清空休息日缓存（API 标记/取消休息日后调用）。"""
    global _rest_days_cache
    from backend.database import DATABASE_LOCK
    with DATABASE_LOCK:
        _rest_days_cache = None


def skip_rest_days(start_dt: datetime) -> datetime:
    """If start_dt falls on a rest day, advance to 00:00 of the next non-rest day."""
    rest_days = _get_rest_days()
    while start_dt.strftime("%Y-%m-%d") in rest_days:
        start_dt = (start_dt + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    return start_dt


def parse_datetime(dt_str: str) -> datetime:
    """Parse a datetime string in 'YYYY-MM-DD HH:MM' or ISO format."""
    if not dt_str:
        return None
    dt_str = dt_str.strip()
    for fmt in (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(dt_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"Cannot parse datetime: {dt_str!r}")


def format_datetime(dt: datetime) -> str:
    """Format a datetime to 'YYYY-MM-DD HH:MM'."""
    return dt.strftime("%Y-%m-%d %H:%M")


def planned_minutes(total) -> int:
    """Round plan work up to whole minutes, with at least one occupied minute."""
    return max(1, math.ceil(total))


def validate_planned_times(start_time, end_time, total_time):
    """Reject invalid calculated arrangements before any business write."""
    start = parse_datetime(start_time) if isinstance(start_time, str) else start_time
    end = parse_datetime(end_time) if isinstance(end_time, str) else end_time
    if start is not None and end is not None and end <= start:
        raise ValueError('该工序计算后结束时间不晚于开始（工时 %s 分钟），请检查工时' % format(float(total_time), 'g'))


def add_working_minutes(start_dt: datetime, minutes: int, rest_days=None) -> datetime:
    """
    Add working minutes to a start datetime, skipping non-working hours.
    Working hours: 00:00 - 21:00 each day (1260 working minutes/day).
    Non-working: 21:00 - 24:00 each day (crosses into next day at 00:00).
    """
    if minutes < 0:
        raise ValueError(f"minutes must be non-negative, got {minutes}")

    current = start_dt
    remaining = minutes
    rest_days = _get_rest_days() if rest_days is None else rest_days
    max_iterations = 365 * 5  # 5 years safety limit
    iteration = 0

    while remaining > 0:
        iteration += 1
        if iteration > max_iterations:
            raise RuntimeError(
                "调度计算超时：可能在过多的休息日上进行了循环。"
                "请检查休息日设置是否正确。"
            )

        # Skip rest days
        current_date_str = current.strftime("%Y-%m-%d")
        if current_date_str in rest_days:
            current = (current + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            continue

        work_end = current.replace(hour=21, minute=0, second=0, microsecond=0)

        if current >= work_end:
            # Past working hours → jump to next day 00:00
            current = (current + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            continue

        available = int((work_end - current).total_seconds() / 60)

        if remaining <= available:
            return current + timedelta(minutes=remaining)

        remaining -= available
        current = (current + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

    # remaining == 0 exact (shouldn't normally reach here, but safe)
    return current


def auto_calc_start(op_id: int, machine_no: str, db) -> datetime:
    """
    Calculate the earliest start time for an operation on a given machine.

    - CNC: checks predecessor (same task, lower op_no via CAST) + machine availability
    - 铣床/钻床: checks only machine availability (no predecessor dependency)

    Returns max of applicable constraints, or current time if none exist.
    """
    op = db.execute(
        "SELECT task_id, op_no, work_type FROM operations WHERE id = ?", (op_id,)
    ).fetchone()
    if not op:
        raise ValueError(f"Operation {op_id} not found")

    task_id = op["task_id"]
    op_no = op["op_no"]
    work_type = op["work_type"] or "CNC"

    # Constraint 1: latest predecessor (CNC only)
    pred_end = None
    if work_type == "CNC":
        predecessor = db.execute(
            """SELECT end_time FROM operations
               WHERE task_id = ? AND work_type = 'CNC'
                 AND CAST(op_no AS INTEGER) < CAST(? AS INTEGER)
                 AND end_time IS NOT NULL
               ORDER BY CAST(op_no AS INTEGER) DESC, sort_order DESC LIMIT 1""",
            (task_id, op_no),
        ).fetchone()
        pred_end = parse_datetime(predecessor["end_time"]) if predecessor else None

    # Constraint 2: machine's last occupied end_time (all types)
    cnc_last = db.execute(
        """SELECT MAX(end_time) as max_end FROM operations
           WHERE machine_no = ? AND end_time IS NOT NULL AND id != ?""",
        (machine_no, op_id),
    ).fetchone()
    cnc_free = (
        parse_datetime(cnc_last["max_end"])
        if cnc_last and cnc_last["max_end"]
        else None
    )

    # Take the later of the applicable constraints
    candidates = [d for d in (pred_end, cnc_free) if d is not None]
    if candidates:
        start = max(candidates)
    else:
        start = datetime.now().replace(second=0, microsecond=0)

    # Advance past rest days
    start = skip_rest_days(start)

    return start


def split_quantities(total: int, num_parts: int) -> List[int]:
    """
    Split total into num_parts proportional parts using ceil rounding.
    Each part = ceil(remaining / (num_parts - i)).
    Guarantees sum(parts) == total.

    Examples:
      split_quantities(5, 3) -> [2, 2, 1]
      split_quantities(7, 3) -> [3, 2, 2]
      split_quantities(10, 4) -> [3, 3, 2, 2]
    """
    if num_parts < 1:
        raise ValueError(f"num_parts must be >= 1, got {num_parts}")
    if total < num_parts:
        raise ValueError(f"total ({total}) must be >= num_parts ({num_parts})")

    parts = []
    remaining = total
    for i in range(num_parts):
        # ceil(remaining / (num_parts - i)) using integer math
        divisor = num_parts - i
        part = (remaining + divisor - 1) // divisor
        parts.append(part)
        remaining -= part

    return parts


def shift_for_rest_day(db, rest_date_str: str, is_adding: bool, rest_days=None):
    """对非冻结已排产业工序做日期级平移，适配休息日标记/取消。

    规则见 docs/superpowers/specs/2026-08-07-rest-day-shift-optimization.md 第 3 节。

    - is_adding=True  → +1 天（标记休息日）
    - is_adding=False → -1 天（取消休息日）
    - 偏移后若新日期仍在任意休息日上，继续同向偏移直到非休息日
    - 保留原始时分秒不变
    - 冻结工序不处理
    """
    shift = 1 if is_adding else -1
    rest_days = _get_rest_days() if rest_days is None else rest_days
    max_iterations = 365 * 5  # safety limit

    ops = db.execute("""
        SELECT * FROM operations
        WHERE machine_no IS NOT NULL AND frozen = 0
          AND start_time IS NOT NULL AND end_time IS NOT NULL
    """).fetchall()

    for op in ops:
        s = parse_datetime(op["start_time"])
        e = parse_datetime(op["end_time"])
        if not s or not e:
            continue

        s_date = s.strftime("%Y-%m-%d")
        e_date = e.strftime("%Y-%m-%d")

        new_s, new_e = s, e
        iterations = 0

        if e_date < rest_date_str:
            # 在休息日 R 之前完成 → 不变
            continue
        elif s_date == rest_date_str:
            # 恰好在 R 开始 → 两个都偏移
            new_s = s + timedelta(days=shift)
            new_e = e + timedelta(days=shift)
            # 跳过连续休息日
            iterations = 0
            while new_s.strftime("%Y-%m-%d") in rest_days:
                iterations += 1
                if iterations > max_iterations:
                    raise RuntimeError(
                        f"工序 {op['id']}: 跳过连续休息日超过上限，请检查休息日设置"
                    )
                new_s = new_s + timedelta(days=shift)
                new_e = new_e + timedelta(days=shift)
        elif s_date < rest_date_str:
            # 跨越 R（开始 < R ≤ 结束）→ 只偏移结束
            new_e = e + timedelta(days=shift)
            iterations = 0
            while new_e.strftime("%Y-%m-%d") in rest_days:
                iterations += 1
                if iterations > max_iterations:
                    raise RuntimeError(
                        f"工序 {op['id']}: 跳过连续休息日超过上限，请检查休息日设置"
                    )
                new_e = new_e + timedelta(days=shift)
            if new_e <= new_s:
                new_e = add_working_minutes(new_s, planned_minutes(op['total_time']), rest_days=rest_days)
        else:
            # 在 R 之后开始 → 两个都偏移
            new_s = s + timedelta(days=shift)
            new_e = e + timedelta(days=shift)
            iterations = 0
            while new_s.strftime("%Y-%m-%d") in rest_days:
                iterations += 1
                if iterations > max_iterations:
                    raise RuntimeError(
                        f"工序 {op['id']}: 跳过连续休息日超过上限，请检查休息日设置"
                    )
                new_s = new_s + timedelta(days=shift)
                new_e = new_e + timedelta(days=shift)

        start_str, end_str = format_datetime(new_s), format_datetime(new_e)
        validate_planned_times(start_str, end_str, op['total_time'])
        db.execute(
            "UPDATE operations SET start_time = ?, end_time = ? WHERE id = ?",
            (start_str, end_str, op["id"]),
        )


def reschedule_all(db):
    """标记/取消休息日后，重算所有非冻结、已排产工序的时间。

    排序规则：按 task_id 分组，CNC 工序按 op_no 升序（保证前序依赖），
    铣床/钻床按 sort_order。冻结工序不参与重排但作为锚点。
    """
    ops = db.execute("""
        SELECT o.* FROM operations o
        WHERE o.machine_no IS NOT NULL AND o.frozen = 0
        ORDER BY o.task_id,
          CASE o.work_type WHEN 'CNC' THEN 1 ELSE 2 END,
          CAST(o.op_no AS INTEGER),
          o.sort_order
    """).fetchall()

    for op in ops:
        start_dt = auto_calc_start(op["id"], op["machine_no"], db)

        # Never move earlier than the existing start time
        existing_start = parse_datetime(op["start_time"]) if op["start_time"] else None
        if existing_start:
            existing_start = skip_rest_days(existing_start)
            if existing_start > start_dt:
                start_dt = existing_start

        total_mins = planned_minutes(op["total_time"])
        end_dt = add_working_minutes(start_dt, total_mins)
        validate_planned_times(format_datetime(start_dt), format_datetime(end_dt), op['total_time'])
        db.execute(
            "UPDATE operations SET start_time = ?, end_time = ? WHERE id = ?",
            (format_datetime(start_dt), format_datetime(end_dt), op["id"]),
        )


def plan_conflicts(db, op):
    """Compare a proposed item against stored plans, including frozen anchors."""
    if not op['start_time'] or not op['end_time']:
        return []
    start, end = parse_datetime(op['start_time']), parse_datetime(op['end_time'])
    conflicts = []
    for other in db.execute('SELECT * FROM operations WHERE id!=? AND start_time IS NOT NULL AND end_time IS NOT NULL', (op['id'],)):
        os_, oe = parse_datetime(other['start_time']), parse_datetime(other['end_time'])
        if op['machine_no'] and other['machine_no'] == op['machine_no'] and start < oe and os_ < end:
            conflicts.append(dict(kind='machine', plan_item_id=other['plan_item_id'], message='同设备时间重叠'))
        if other['task_id'] == op['task_id']:
            try: order, other_order = int(op['op_no']), int(other['op_no'])
            except (ValueError, TypeError): continue
            if (order < other_order and end > os_) or (order > other_order and start < oe):
                conflicts.append(dict(kind='sequence', plan_item_id=other['plan_item_id'], message='工序先后冲突'))
    return conflicts


def update_plan_hours(plan_item_id: str, hours: dict, preview=False, override_conflicts=False, add_extra_minutes=None) -> dict:
    """Recalculate this item's complete quantity, leaving all other plans untouched."""
    import math
    import json
    from backend.database import get_db
    from backend.services.card_import import _validated_hours
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('''SELECT o.*,COALESCE(o.quantity,t.quantity) AS plan_quantity
            FROM operations o JOIN tasks t ON t.id=o.task_id WHERE plan_item_id=?''', (plan_item_id,)).fetchone()
        if row is None: raise ValueError('计划项不存在')
        from backend.services.plan_state import guard_current
        guard_current(db,row)
        before = dict(row)
        if row['frozen']: raise ValueError('计划项已冻结，请先解冻')
        allowed = ('prep_time','process_time','setup_time','parts_per_fixture','extra_time')
        if add_extra_minutes is not None:
            if type(add_extra_minutes) is not int or not 0<=add_extra_minutes<=10000:raise ValueError('追加工时必须为0至10000分钟整数')
            hours=dict(extra_time=float(row['extra_time'] or 0)+add_extra_minutes)
        if not isinstance(hours,dict) or not hours or set(hours)-set(allowed): raise ValueError('无效本批工时字段')
        proposed = dict(before); proposed.update(hours)
        values = _validated_hours(proposed, row['work_type'] or 'CNC')
        extra = proposed['extra_time'] or 0
        if isinstance(extra,bool): raise ValueError('追加工时必须为非负有限数')
        try: extra = float(extra)
        except (ValueError,TypeError,OverflowError): raise ValueError('追加工时必须为非负有限数')
        if not math.isfinite(extra) or extra < 0: raise ValueError('追加工时必须为非负有限数')
        total = values['prep_time'] + math.ceil(row['plan_quantity']/values['parts_per_fixture'])*(values['process_time']+values['setup_time']) + extra
        if not math.isfinite(total): raise ValueError('总工时超出支持范围')
        proposed.update(values,extra_time=extra,total_time=total)
        if row['start_time']:
            proposed['end_time'] = format_datetime(add_working_minutes(parse_datetime(row['start_time']), planned_minutes(total)))
        validate_planned_times(proposed['start_time'], proposed['end_time'], total)
        conflicts = plan_conflicts(db, proposed)
        result = dict(before=before,after=proposed,conflicts=conflicts,applied=False,
                      requires_confirmation=bool(conflicts and not override_conflicts))
        if preview or result['requires_confirmation']: return result
        db.execute('''UPDATE operations SET prep_time=?,process_time=?,setup_time=?,parts_per_fixture=?,
            extra_time=?,total_time=?,end_time=? WHERE plan_item_id=?''',
            (values['prep_time'],values['process_time'],values['setup_time'],values['parts_per_fixture'],extra,total,proposed['end_time'],plan_item_id))
        # Local per-child origin; original imported hours and the historical ledger stay intact.
        if add_extra_minutes is None:
            db.execute('INSERT OR REPLACE INTO config(key,value) VALUES (?,?)',
                       ('plan_hours:'+plan_item_id,json.dumps(dict(source='manual',hours=values))))
        from backend.services.plan_state import record_event
        record_event(db,plan_item_id,'hours',before,proposed)
        result['applied'] = True
        return result
