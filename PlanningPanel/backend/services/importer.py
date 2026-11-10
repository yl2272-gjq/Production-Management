"""
Task import service: parse uploaded Excel, match work hours, calculate total time.

Operations are inserted via executemany for speed (100× vs per-row execute).
Tasks are inserted individually so we can collect their auto-generated IDs.
"""

import math
from decimal import Decimal, InvalidOperation
from datetime import datetime
from uuid import uuid4

from backend.database import get_db
from backend.utils.excel_utils import read_excel_rows
from backend.utils.normalize import normalize_key, normalize_text


def import_tasks_from_excel(file_path: str) -> dict:
    """
    Parse a production task Excel file, match each drawing number against
    the work_hours table, create tasks + operations, and return a summary.

    Matching: task.图号 ↔ work_hours.零件号
    Total time = prep_time + cycles × (process_time + setup_time)
    where cycles = ceil(quantity / parts_per_fixture)

    Returns: {"tasks_imported": N, "operations_created": N, "errors": [...]}
    """
    try:
        raw_rows = read_excel_rows(file_path)
    except Exception as e:
        return {"tasks_imported": 0, "operations_created": 0, "errors": [f"Failed to read Excel: {e}"]}

    if not raw_rows:
        return {"tasks_imported": 0, "operations_created": 0, "errors": ["No data rows found in Excel file"]}

    errors = []
    tasks_imported = 0
    operations_created = 0

    with get_db() as db:
        for row in raw_rows:
            seq = row.get("序号", "")
            task_no = normalize_key(str(row.get("任务号", ""))) if row.get("任务号") else ""
            drawing_no = normalize_key(str(row.get("图号", ""))) if row.get("图号") else ""
            part_name = normalize_text(str(row.get("零件名", ""))) if row.get("零件名") else ""
            quantity_raw = row.get("数量", 0)
            deadline_raw = row.get("完成时间")

            if not drawing_no:
                errors.append(f"Row seq={seq}: missing 图号, skipped")
                continue

            try:
                value=Decimal(str(quantity_raw))
                if (isinstance(quantity_raw,bool) or not value.is_finite() or value<=0 or
                        value!=value.to_integral_value() or value>9223372036854775807):
                    raise ValueError('not a supported positive integer')
                quantity=int(value)
            except (ValueError, TypeError, InvalidOperation):
                errors.append(f"任务 {task_no} / 图号 {drawing_no}：数量 '{quantity_raw}' 须为范围内正整数，本行未导入；请核对原Excel后重试")
                continue

            deadline = None
            if deadline_raw:
                if isinstance(deadline_raw, datetime):
                    deadline = deadline_raw.strftime("%Y-%m-%d")
                else:
                    deadline = str(deadline_raw).strip()

            # Match work hours (case-insensitive), ordered by work_type priority then op_no
            wh_rows = db.execute(
                """SELECT * FROM work_hours
                   WHERE part_no = ? COLLATE NOCASE
                   ORDER BY
                     CASE work_type
                       WHEN 'CNC' THEN 1
                       WHEN '铣床' THEN 2
                       WHEN '钻床' THEN 3
                       ELSE 4
                     END,
                     CASE WHEN work_type = 'CNC' THEN CAST(op_no AS INTEGER) ELSE 0 END,
                     op_no""",
                (drawing_no,),
            ).fetchall()

            if not wh_rows:
                errors.append(f"Drawing '{drawing_no}' (part '{part_name}'): no matching work hours found")
                continue

            # Check duplicate
            existing = db.execute(
                """SELECT id FROM tasks WHERE task_no = ? AND drawing_no = ?
                   AND NOT EXISTS (SELECT 1 FROM card_import_cards c WHERE c.task_id=tasks.id)""",
                (task_no, drawing_no),
            ).fetchone()
            if existing:
                errors.append(f"Task {task_no} / {drawing_no}: already imported, skipped")
                continue

            # Insert task (one-per-row to capture lastrowid)
            cursor = db.execute(
                """INSERT INTO tasks (task_no, drawing_no, part_name, quantity, deadline)
                   VALUES (?, ?, ?, ?, ?)""",
                (task_no, drawing_no, part_name, quantity, deadline),
            )
            task_id = cursor.lastrowid
            tasks_imported += 1

            # Build operation rows for this task, then executemany
            op_values = []
            wh_list = [dict(wh) for wh in wh_rows]
            for sort_idx, wh in enumerate(wh_list):
                prep = float(wh.get("prep_time") or 0)
                proc = float(wh.get("process_time") or 0)
                setup = float(wh.get("setup_time") or 0)
                ppf = int(wh.get("parts_per_fixture") or 1)
                if ppf < 1:
                    ppf = 1
                cycles = math.ceil(quantity / ppf)
                total = prep + cycles * (proc + setup)

                op_values.append((
                    task_id,
                    wh["op_no"],
                    wh.get("op_content"),
                    prep,
                    proc,
                    setup,
                    0,        # extra_time
                    total,
                    quantity,
                    sort_idx,
                    ppf,       # parts_per_fixture snapshot
                    wh.get("work_type", "CNC"),
                    str(uuid4()),
                ))
                operations_created += 1

            db.executemany(
                """INSERT INTO operations
                   (task_id, op_no, op_content, prep_time, process_time, setup_time,
                    extra_time, total_time, quantity, sort_order, parts_per_fixture, work_type, plan_item_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                op_values,
            )

    return {
        "tasks_imported": tasks_imported,
        "operations_created": operations_created,
        "errors": errors,
    }
