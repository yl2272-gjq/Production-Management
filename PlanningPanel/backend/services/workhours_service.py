"""
Work hours data management service.
CRUD operations on the work_hours table.
Supports multi-worktype: CNC, 铣床, 钻床.
"""

from backend.database import get_db, serialized
from backend.utils.normalize import normalize_key, normalize_text
from typing import Optional, Dict, Any
from backend.services.automatic_tasks import hours_changed
from backend.services.ledger_changes import record_batch


# ── Sheet configuration ───────────────────────────────────────────────

SHEET_CONFIG: Dict[str, Dict[str, Any]] = {
    "CNC工时": {
        "work_type": "CNC",
        "columns": {
            "产品号": "product_no",
            "零件号": "part_no",
            "零件名": "part_name",
            "工序号": "op_no",
            "工序内容": "op_content",
            "准备时间": "prep_time",
            "工序工时": "process_time",
            "装夹工时": "setup_time",
            "一板几件": "parts_per_fixture",
        },
        "defaults": {"setup_time": 0, "parts_per_fixture": 1},
    },
    "铣床工时": {
        "work_type": "铣床",
        "columns": {
            "产品号": "product_no",
            "零件号": "part_no",
            "零件名称": "part_name",
            "工序号": "op_no",
            "工序内容": "op_content",
            "新准备工时": "prep_time",
            "新工序工时": "process_time",
        },
        "defaults": {"setup_time": 0, "parts_per_fixture": 1},
    },
    "钻床工时": {
        "work_type": "钻床",
        "columns": {
            "产品号": "product_no",
            "零件号": "part_no",
            "零件名": "part_name",
            "工序号": "op_no",
            "工序内容": "op_content",
            "新准备工时": "prep_time",
            "新工序工时": "process_time",
        },
        "defaults": {"setup_time": 0, "parts_per_fixture": 1},
    },
}


# ── CRUD ───────────────────────────────────────────────────────────────

_MANUAL_REQUIRED={'part_no':'零件号','op_no':'工序号','part_name':'零件名','op_content':'工序内容'}


def _validate_manual_row(db,row,own_id=None):
    if row.get('work_type') not in ('CNC','铣床','钻床'):
        raise ValueError('加工类型必须是 CNC / 铣床 / 钻床')
    missing=[label+'不能为空' for field,label in _MANUAL_REQUIRED.items()
             if row.get(field) is None or not str(row[field]).strip()]
    if missing:raise ValueError('、'.join(missing))
    from backend.services.hours_import_service import _key
    key=_key(row)
    for other in db.execute('SELECT id,part_no,op_no,work_type FROM work_hours ORDER BY id'):
        if other['id']!=own_id and _key(other)==key:
            raise ValueError('台账里已有相同的记录：零件号 %s、工序号 %s、加工类型 %s（记录号 %s），请直接修改那一条'%(*key,other['id']))

def get_work_hour(wh_id: int) -> Optional[dict]:
    with get_db() as db:
        row=db.execute('SELECT * FROM work_hours WHERE id=?',(wh_id,)).fetchone()
        return dict(row) if row else None

def list_work_hours(
    search: str = "",
    page: int = 1,
    page_size: int = 50,
    work_type: Optional[str] = None,
) -> dict:
    """List work hours with optional search, work_type filter, and pagination."""
    with get_db() as db:
        clauses = []
        params = []
        if search:
            clauses.append("(part_no LIKE ? OR part_name LIKE ? OR product_no LIKE ?)")
            like = f"%{search}%"
            params.extend([like, like, like])
        if work_type:
            clauses.append("work_type = ?")
            params.append(work_type)

        where_clause = ""
        if clauses:
            where_clause = "WHERE " + " AND ".join(clauses)

        # Count total
        total_row = db.execute(
            f"SELECT COUNT(*) as cnt FROM work_hours {where_clause}", params
        ).fetchone()
        total = total_row["cnt"]

        # Fetch page
        offset = (page - 1) * page_size
        rows = db.execute(
            f"SELECT * FROM work_hours {where_clause} ORDER BY id LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()

        items = [dict(r) for r in rows]
        return {"items": items, "total": total, "page": page, "page_size": page_size}


def insert_ledger_row(db, data: dict, source: dict) -> dict:
    """Insert and audit one work hour record in the caller's transaction."""
    work_type = data.get("work_type", "CNC")
    _validate_manual_row(db, dict(data, work_type=work_type))
    cursor = db.execute(
        """INSERT INTO work_hours (product_no, part_no, part_name, op_no, op_content,
           prep_time, process_time, setup_time, parts_per_fixture, work_type)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            data.get("product_no") or "",
            normalize_key(data["part_no"]) if data.get("part_no") else "",
            normalize_text(data.get("part_name", "") or ""),
            str(data["op_no"]),
            normalize_text(data.get("op_content", "") or ""),
            data.get("prep_time", 0),
            data.get("process_time", 0),
            data.get("setup_time", 0),
            data.get("parts_per_fixture", 1),
            work_type,
        ),
    )
    row = dict(db.execute("SELECT * FROM work_hours WHERE id = ?", (cursor.lastrowid,)).fetchone())
    record_batch(db, 'manual_create', source, [], [row])
    hours_changed(db)
    return row


def create_work_hour(data: dict) -> dict:
    """Insert a new work hour record."""
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        return insert_ledger_row(db, data, {'page': 'workhours'})


def update_work_hour(wh_id: int, data: dict) -> Optional[dict]:
    """Validate the merged row before writing; absent fields retain existing values."""
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute("SELECT * FROM work_hours WHERE id = ?", (wh_id,)).fetchone()
        if not existing:
            return None

        # Build SET clause from non-None fields
        allowed_fields = [
            "product_no", "part_no", "part_name", "op_no", "op_content",
            "prep_time", "process_time", "setup_time", "parts_per_fixture",
            "work_type",
        ]
        normalize_fields = {
            "part_no": normalize_key,
            "part_name": normalize_text,
            "op_content": normalize_text,
        }
        sets = []
        params = []
        final=dict(existing)
        for field in allowed_fields:
            if field in data and (data[field] is not None or field in _MANUAL_REQUIRED):
                value = data[field]
                if value is not None and field in normalize_fields:
                    value = normalize_fields[field](value)
                elif value is not None and field == "op_no":
                    value = str(value)
                final[field]=value
                sets.append(f"{field} = ?")
                params.append(value)

        _validate_manual_row(db,final,wh_id)
        if not sets:
            return dict(existing)

        sets.append("updated_at = datetime('now', 'localtime')")
        params.append(wh_id)

        db.execute(f"UPDATE work_hours SET {', '.join(sets)} WHERE id = ?", params)
        row = db.execute("SELECT * FROM work_hours WHERE id = ?", (wh_id,)).fetchone()
        counts=record_batch(db,'manual_update',{'page':'workhours'},[dict(existing)],[dict(row)])
        if any(counts.values()):hours_changed(db)
        return dict(row)


def delete_work_hour(wh_id: int) -> bool:
    """Delete a work hour record. Returns True if deleted, False if not found."""
    with get_db() as db:
        existing = db.execute("SELECT * FROM work_hours WHERE id = ?", (wh_id,)).fetchone()
        if not existing:
            return False
        db.execute("DELETE FROM work_hours WHERE id = ?", (wh_id,))
        record_batch(db,'manual_delete',{'page':'workhours'},[dict(existing)],[])
        hours_changed(db)
        return True


# Workbook import API remains available from this module for existing callers.
from backend.services.hours_import_service import (
    preview_work_hours_import, apply_work_hours_import, seed_work_hours_from_excel,
    import_work_hours_from_excel, _snapshot, _preview_path, FIELDS,
)
