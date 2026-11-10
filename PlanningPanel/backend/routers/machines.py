"""Machines list API."""
from fastapi import APIRouter
from backend.database import get_db
from backend.schemas import MachineOut
from typing import List

router = APIRouter(prefix="/api/machines", tags=["machines"])


@router.get("/", response_model=List[MachineOut])
def list_machines():
    with get_db() as db:
        rows = db.execute(
            "SELECT * FROM machines ORDER BY display_order"
        ).fetchall()
        return [dict(r) for r in rows]
