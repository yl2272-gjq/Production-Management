"""
Work hours database maintenance API routes.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from ntpath import basename
from pathlib import Path
from tempfile import gettempdir
from typing import List, Dict, Optional

from fastapi import APIRouter, UploadFile, File, HTTPException, Query, Body
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from zipfile import BadZipFile
from openpyxl.utils.exceptions import InvalidFileException
from uuid import uuid4
from pydantic import BaseModel, Field
from backend.database import get_db
from backend.runtime_config import get_config
from backend.schemas import WorkHourIn, WorkHourUpdate, WorkHourOut, WorkHourPage
from backend.services.hours_import_service import _preview_path
from backend.services.ledger_export import LedgerNotExportable, export_ledger_xlsx
from backend.services.ledger_reconcile import build_reconcile_xlsx
from backend.services.workhours_service import (
    list_work_hours,
    create_work_hour,
    update_work_hour,
    delete_work_hour,
    seed_work_hours_from_excel,
    import_work_hours_from_excel,
    get_work_hour, preview_work_hours_import, apply_work_hours_import,
)

router = APIRouter(prefix="/api/workhours", tags=["workhours"])


def _download_path():
    temp_dir = Path(get_config().get('temp_dir') or gettempdir())
    temp_dir.mkdir(parents=True, exist_ok=True)
    return temp_dir / ('workhours-' + uuid4().hex + '.xlsx')


def _xlsx_attachment(path, title):
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d-%H%M')
    return FileResponse(
        path,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        filename=f'{title}-{stamp}.xlsx',
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


@router.get('/export/xlsx', response_class=FileResponse)
def export_work_hours():
    path = _download_path()
    try:
        with get_db() as db:
            export_ledger_xlsx(db, path)
    except LedgerNotExportable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        path.unlink(missing_ok=True)
        raise

    return _xlsx_attachment(path, '工时台账')


@router.get('/import/{preview_id}/reconcile', response_class=FileResponse)
def reconcile_work_hours(preview_id: str):
    try:
        preview = json.loads(_preview_path(preview_id).read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail='导入预览不存在，请重新预览') from exc

    path = _download_path()
    try:
        with get_db() as db:
            build_reconcile_xlsx(preview, db, path)
    except ValueError as exc:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return _xlsx_attachment(path, '台账核对')


@router.get('/{wh_id}', response_model=WorkHourOut)
def get_work_hour_by_id(wh_id: int):
    row=get_work_hour(wh_id)
    if row is None:raise HTTPException(status_code=404,detail='工时记录不存在，请刷新列表')
    return row


class ImportApplyIn(BaseModel):
    preview_id: str
    overwrite_ids: List[int] = Field(default_factory=list)
    choices: Dict[str,str] = Field(default_factory=dict)
    confirm_initialize: bool = False
    acknowledge_missing_types: bool = False
    acknowledge_zero_hours: bool = False


@router.post('/import/apply')
def apply_import(data: ImportApplyIn):
    try:return apply_work_hours_import(data.preview_id,data.overwrite_ids,data.choices,data.confirm_initialize,data.acknowledge_missing_types,require_prepared=True,acknowledge_zero_hours=data.acknowledge_zero_hours)
    except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
    except OSError as exc:raise HTTPException(status_code=503,detail='备份或文件读取失败，未替换台账；请核查本地文件与权限')


@router.get("/", response_model=WorkHourPage)
def get_work_hours(
    search: str = Query("", description="Search by part_no, part_name, or product_no"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    work_type: str = Query("", description="Filter by work_type: CNC, 铣床, 钻床"),
):
    """List work hours with search, work_type filter, and pagination."""
    return list_work_hours(search=search, page=page, page_size=page_size, work_type=work_type or None)


@router.post("/", response_model=WorkHourOut)
def add_work_hour(data: WorkHourIn):
    """Add a new work hour record."""
    try:return create_work_hour(data.model_dump())
    except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))


@router.put("/{wh_id}", response_model=WorkHourOut)
def edit_work_hour(wh_id: int, data: WorkHourUpdate):
    """Update specific fields of a work hour record."""
    try:result = update_work_hour(wh_id, data.model_dump(exclude_unset=True))
    except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
    if result is None:
        raise HTTPException(status_code=404, detail="Work hour record not found")
    return result


@router.delete("/{wh_id}")
def remove_work_hour(wh_id: int):
    """Delete a work hour record."""
    ok = delete_work_hour(wh_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Work hour record not found")
    return {"ok": True}


@router.post("/seed")
def seed_from_default_excel(data: Optional[ImportApplyIn] = Body(None), prepare_only: bool = Query(False)):
    """Legacy no-body call previews only; replacement binds an uploaded validated file."""
    if data is not None:
        try:return apply_work_hours_import(data.preview_id,data.overwrite_ids,data.choices,data.confirm_initialize,data.acknowledge_missing_types,expected_mode='initialize',prepare_only=prepare_only,require_prepared=True,acknowledge_zero_hours=data.acknowledge_zero_hours)
        except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
        except OSError as exc:raise HTTPException(status_code=503,detail='备份或文件读取失败，未替换台账；请核查本地文件与权限')
    if prepare_only:raise HTTPException(status_code=400,detail='请先上传并完整预览初始化文件')
    import os
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    file_path = os.path.join(base_dir, "机加车间工时台账.xlsx")
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="机加车间工时台账.xlsx not found in project root")
    try:return seed_work_hours_from_excel(file_path)
    except (ValueError, BadZipFile, InvalidFileException) as exc:raise HTTPException(status_code=400,detail='台账预览失败：'+str(exc))


@router.post("/import")
async def import_work_hours(
    file: UploadFile = File(...),
    mode: str = Query('append'),
):
    """Upload and preview; the separate apply request writes only selected changes."""
    from backend.runtime_config import get_config
    upload_dir = (get_config()['upload_dir'] if 'CNC_CONFIG' in os.environ else
                  os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "uploads"))
    os.makedirs(upload_dir, exist_ok=True)
    file_path = os.path.join(upload_dir, '工时上传-'+uuid4().hex+'.xlsx')
    with open(file_path, "wb") as f:
        f.write(await file.read())

    try:
        if mode != 'append':
            return preview_work_hours_import(file_path, mode=mode)
        result = preview_work_hours_import(file_path, mode=mode, persist=False)
        saved = dict(result, source_filename=basename(file.filename or ''))
        _preview_path(result['preview_id']).write_text(
            json.dumps(saved, ensure_ascii=False, allow_nan=False), encoding='utf-8',
        )
        return result
    except (ValueError, BadZipFile, InvalidFileException) as exc:
        os.remove(file_path)
        raise HTTPException(status_code=400,detail='工时Excel预览失败：'+str(exc))
    # Keep the uploaded bytes for hash-bound apply; cancel never writes the ledger.

