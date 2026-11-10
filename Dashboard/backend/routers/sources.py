"""Manual POST and the process worker collect sources; GETs read durable local cache."""
from typing import Optional
from datetime import date, timedelta
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from backend.source_cache import default_cache, UNITS, CacheError

router = APIRouter(prefix='/api/sources', tags=['sources'])

class HiddenGroupIn(BaseModel):
    task_no:str
    material_code:str
    procedure_code:str
    hidden:bool

@router.post('/hidden')
def api_set_hidden(payload:HiddenGroupIn):
    try:return default_cache(validate_sources=False).set_hidden(payload.task_no,payload.material_code,payload.procedure_code,payload.hidden)
    except (CacheError,ValueError) as exc:raise HTTPException(status_code=409,detail=str(exc)) from exc

@router.post('/refresh')
def api_refresh_sources():
    try: return default_cache().refresh_sources(force=True, trigger='manual')
    except CacheError as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc

@router.get('/version')
def api_source_version():
    try: return default_cache(validate_sources=False).version_info()
    except CacheError as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc

@router.get('/status')
def api_source_status():
    try: return default_cache(validate_sources=False).states()
    except CacheError as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc

@router.get('/summary')
def api_card_summary(unit: Optional[str] = None, search: Optional[str] = None,
                     limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0),status:Optional[str]=None,legacy_offset:int=Query(0,ge=0),include_revoked:bool=False,page_by:Optional[str]=None):
    if unit and unit not in UNITS:
        raise HTTPException(status_code=422, detail='无效单位')
    if page_by not in (None,'row','part'):raise HTTPException(status_code=422,detail='无效分页方式')
    if status and status not in ('complete','incomplete','unknown','data_error'):raise HTTPException(status_code=422,detail='无效合格状态')
    try: return default_cache(validate_sources=False).summary(unit=unit, search=search,limit=limit,offset=offset,status=status,legacy_offset=legacy_offset,include_revoked=include_revoked,page_by=None if page_by=='row' else page_by)
    except CacheError as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc

@router.get('/details')
def api_card_details(task_no:str,material_code:str,procedure_code:str,snapshot:str,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0),unit:Optional[str]=None,include_revoked:bool=False):
    if unit and unit not in UNITS:raise HTTPException(status_code=422,detail='无效单位')
    try:return default_cache(validate_sources=False).details(task_no,material_code,procedure_code,offset,limit,snapshot,unit,include_revoked)
    except CacheError as exc:raise HTTPException(status_code=503,detail=str(exc)) from exc

def _date(value):
    if value is None or value=='':return None
    try:parsed=date.fromisoformat(value)
    except ValueError:parsed=None
    if parsed is None or parsed.isoformat()!=value:raise HTTPException(status_code=422,detail='日期格式应为 YYYY-MM-DD')
    if parsed>date.max-timedelta(days=15):raise HTTPException(status_code=422,detail='日期超出可查询范围')
    return parsed

@router.get('/daily')
def api_daily_report(unit:str,day:Optional[str]=Query(None,alias='date'),search:Optional[str]=None,offset:int=Query(0,ge=0),limit:int=Query(20,ge=1,le=50)):
    try:return default_cache(validate_sources=False).daily_report(unit,_date(day),search,offset,limit)
    except ValueError as exc:raise HTTPException(status_code=422,detail=str(exc)) from exc
    except CacheError as exc:raise HTTPException(status_code=503,detail=str(exc)) from exc

@router.get('/daily/details')
def api_daily_details(unit:str,task_no:str,material_code:str,procedure_code:str,snapshot:str,day:Optional[str]=Query(None,alias='date'),offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=100)):
    try:return default_cache(validate_sources=False).daily_details(unit,_date(day),task_no,material_code,procedure_code,snapshot,offset,limit)
    except ValueError as exc:raise HTTPException(status_code=422,detail=str(exc)) from exc
    except CacheError as exc:raise HTTPException(status_code=503,detail=str(exc)) from exc

@router.get('/machine-plan')
def api_machine_plan(start:Optional[str]=None,days:int=Query(8,ge=1,le=14)):
    try:return default_cache(validate_sources=False).machine_plan(_date(start),days)
    except CacheError as exc:raise HTTPException(status_code=503,detail=str(exc)) from exc
