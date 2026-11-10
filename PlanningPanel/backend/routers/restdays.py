"""
Rest day / holiday calendar API routes.
"""

from fastapi import APIRouter, HTTPException
from datetime import datetime
from backend.database import get_db
from backend.schemas import RestDayIn, RestDayOut, RestDaysListOut
from backend.services.scheduling import invalidate_rest_days_cache, shift_for_rest_day

router = APIRouter(prefix="/api/rest-days", tags=["rest-days"])


@router.get("", response_model=RestDaysListOut)
def list_rest_days():
    """List all rest days ordered by date."""
    with get_db() as db:
        rows = db.execute(
            "SELECT date, label FROM rest_days ORDER BY date"
        ).fetchall()
        return {"rest_days": [dict(r) for r in rows]}


@router.post("", response_model=RestDayOut)
def upsert_rest_day(data: RestDayIn):
    """Mark a date as a rest day (or update its label if already marked)."""
    # Basic date format validation
    try:
        if datetime.strptime(data.date,'%Y-%m-%d').strftime('%Y-%m-%d')!=data.date: raise ValueError()
    except (ValueError,TypeError):
        raise HTTPException(status_code=400, detail="日期格式错误，应为 YYYY-MM-DD")

    with get_db() as db:
        existed=db.execute('SELECT label FROM rest_days WHERE date=?',(data.date,)).fetchone()
        db.execute(
            "INSERT OR REPLACE INTO rest_days (date, label) VALUES (?, ?)",
            (data.date, data.label),
        )
        # Published rest days are part of the plan snapshot; any real change makes the plan pending.
        if not existed or (existed[0] or '')!=(data.label or ''):
            db.execute('UPDATE query_revision SET revision=revision+1,plan_revision=plan_revision+1 WHERE singleton=1')
        # Calendar and its plan shifts commit atomically; label edits do not shift twice.
        if not existed:
            days={r[0] for r in db.execute('SELECT date FROM rest_days')}
            try:
                shift_for_rest_day(db,data.date,is_adding=True,rest_days=days)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        invalidate_rest_days_cache()

        row = db.execute(
            "SELECT date, label FROM rest_days WHERE date = ?", (data.date,)
        ).fetchone()
        return dict(row)


@router.delete("/{date}")
def delete_rest_day(date: str):
    """Remove a rest day marking."""
    with get_db() as db:
        existed=db.execute('SELECT 1 FROM rest_days WHERE date=?',(date,)).fetchone()
        db.execute("DELETE FROM rest_days WHERE date = ?", (date,))
        if existed:
            db.execute('UPDATE query_revision SET revision=revision+1,plan_revision=plan_revision+1 WHERE singleton=1')
            days={r[0] for r in db.execute('SELECT date FROM rest_days')}
            try:
                shift_for_rest_day(db,date,is_adding=False,rest_days=days)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        invalidate_rest_days_cache()

        return {"ok": True, "date": date}
