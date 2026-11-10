"""扫码解析路由。"""

from fastapi import APIRouter, Body, Header
from fastapi.responses import JSONResponse

from backend.services import reporting, corrections, first_article
from backend import auth, database

router = APIRouter(prefix="/api", tags=["scan"])


def _enforce_mode(body):
    """R#11：班组模式路由错误转 HTTP 403（其余业务错误保持 200 + ok:false 信封）。"""
    if body.get("ok") is False and body.get("code") == "WRONG_TEAM_MODE":
        return JSONResponse(status_code=403, content=body)
    return body


@database.business_serialized
def _scope_call(payload, mode, function, *args):
    try:
        session=auth.get_session(payload.get('session_id'))
        if not session: return function(*args)
        if mode is not None and mode!=session.get('mode'):
            message='检验账号请使用检验登记' if session.get('mode')=='quality' else '生产账号请使用交检登记'
            return JSONResponse(status_code=403,content=dict(ok=False,code='WRONG_TEAM_MODE',message=message))
        auth.require_access(payload.get('session_id'),payload.get('unit_code'),mode,
                            payload.get('team_id') or payload.get('team'))
        if payload.get('mode') is not None and payload['mode']!=session['mode']:
            raise auth.AccessDenied('客户端模式与账号不一致')
        return _enforce_mode(function(*args))
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))


@router.post("/scan")
def scan(payload: dict = Body(...)):
    """POST /api/scan {session_id, raw} → 扫码解析（见 backend/API.md）。"""
    return _scope_call(payload,None,reporting.do_scan,payload.get('session_id'),payload.get('raw'))


@router.post("/report")
def report(payload: dict = Body(...)):
    """POST /api/report {session_id, mapping_id, quantity} → 交检报工。"""
    payload = payload or {}
    return _scope_call(payload,'production',reporting.submit_compat,
        payload.get("session_id"), payload.get('request_id'), payload.get("mapping_id"),
        dict(production_qty=payload.get("quantity")), 'production'
    )


@router.post('/direct')
def direct(payload:dict=Body(...)):
    values = dict(production_qty=payload['quantity']) if 'quantity' in payload else dict(
        qualified_qty=payload.get('qualified_qty'), scrap_qty=payload.get('scrap_qty'))
    return _scope_call(payload,'direct',reporting.submit_compat,payload.get('session_id'),
                       payload.get('request_id'), payload.get('mapping_id'), values,'direct')


@router.post("/qc")
def qc(payload: dict = Body(...)):
    """POST /api/qc {session_id, mapping_id, qualified_qty, rejected_qty} → 检验报工。"""
    payload = payload or {}
    return _scope_call(payload,'quality',reporting.submit_compat,
        payload.get("session_id"), payload.get('request_id'), payload.get("mapping_id"),
        dict(qualified_qty=payload.get("qualified_qty"), scrap_qty=payload.get("rejected_qty")), 'quality'
    )


@router.post("/void")
def void(payload: dict = Body(...)):
    """POST /api/void {session_id, kind, record_id} → 当班撤销（kind: 'report' | 'qc'）。"""
    payload = payload or {}
    return _scope_call(payload,None,reporting.do_void,payload.get("session_id"), payload.get("kind"), payload.get("record_id"))


@router.get("/list")
def list_records(session_id: str = Header('',alias='X-CNC-Session')):
    """GET /api/list?session_id= → 本班组今日记录 + 合计。"""
    return reporting.do_list(session_id)


@router.post('/correct')
def correct(payload: dict = Body(...)):
    try:
        return corrections.correct_report(payload.get('session_id'), payload.get('request_id'),
            payload.get('record_id'), payload.get('expected_revision'), payload.get('values'), payload.get('reason'),
            {k:payload.get(k) for k in ('unit_code','mode','team_id')})
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403, content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))


@router.get('/history')
def history(session_id: str = Header('',alias='X-CNC-Session'), sfc: str='', task_no: str='',
            mode: str='', state: str='all', date: str='', team: str='',limit: int=50,offset: int=0):
    return corrections.history(session_id,sfc=sfc,task_no=task_no,mode=mode,state=state,date=date,team=team,limit=limit,offset=offset)


@router.get('/audit')
def audit(record_id: str = '', session_id: str = Header('',alias='X-CNC-Session')):
    try:
        return corrections.audit_report(session_id, record_id)
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403, content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))


@router.post('/submit')
def submit(payload: dict = Body(...)):
    try:
        return reporting.submit_report(payload.get('session_id'),payload.get('request_id'),
            payload.get('card_op_id'),payload.get('values'),{k:payload.get(k) for k in ('unit_code','mode','team_id')})
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))


@router.post('/requests/status')
def request_status(payload: dict = Body(...)):
    try:
        return reporting.request_status(payload.get('session_id'),payload.get('request_id'),payload.get('identity'),payload.get('original_session_id'))
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))


@router.post('/first-article')
def record_first_article(payload: dict = Body(...)):
    try:
        return first_article.record(payload.get('session_id'), payload.get('request_id'),
            payload.get('card_op_id'), payload.get('result'), payload.get('note', ''),
            {k: payload.get(k) for k in ('unit_code', 'mode', 'team_id')})
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403, content=dict(ok=False, code='ACCESS_DENIED', message=str(exc)))


@router.post('/first-article/void')
def void_first_article(payload: dict = Body(...)):
    try:
        return first_article.void(payload.get('session_id'), payload.get('request_id'),
                                  payload.get('record_uid'), payload.get('reason'))
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403, content=dict(ok=False, code='ACCESS_DENIED', message=str(exc)))


@router.get('/first-article')
def first_article_status(card_op_id: str = '', session_id: str = Header('', alias='X-CNC-Session')):
    try:
        return first_article.get_status(session_id, card_op_id)
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403, content=dict(ok=False, code='ACCESS_DENIED', message=str(exc)))
