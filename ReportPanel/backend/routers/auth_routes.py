"""班组登录 / 班组列表路由。"""

from fastapi import APIRouter, Body, Header
from fastapi.responses import JSONResponse
import sqlite3

import backend.database as database
from backend import auth

router = APIRouter(prefix="/api", tags=["auth"])


@router.post("/login")
def login(payload: dict = Body(...)):
    """POST /api/login {team, pwd} → {session_id, team, position}"""
    team = (payload or {}).get("username") or (payload or {}).get("team")
    pwd = (payload or {}).get("pwd")
    try: session_id = auth.login(team, pwd, payload.get('previous_session_id'))
    except auth.PasswordChangeRequired:
        return dict(ok=False,code='PASSWORD_CHANGE_REQUIRED',message='首次登录请先修改密码')
    if session_id is None:
        return {"ok": False, "code": "AUTH_FAILED", "message": "口令错误，请重新输入"}
    session = auth.get_session(session_id)
    from backend.services.task_catalog import enqueue_refresh
    statuses = {unit:enqueue_refresh(unit,session_id)
                for unit in sorted({s['unit_code'] for s in session.get('scopes',[])})}
    return dict({
        "ok": True,
        "session_id": session_id,
        "team": session["team"],
        "position": session["position"],
    }, **{k:session.get(k) for k in ('account_id','revision','username','unit_code','mode','role','scopes','team_id','correction_scope')},
        task_status=statuses.get(session.get('unit_code')),task_statuses=statuses)


@router.post('/account/password')
def account_password(payload:dict=Body(...)):
    try: changed = auth.change_password(payload.get('username'),payload.get('old_pwd'),payload.get('new_pwd'))
    except sqlite3.Error: changed = False
    if not changed:
        return dict(ok=False,code='PASSWORD_CHANGE_FAILED',message='密码修改失败，请核对账号、原密码及新密码，或联系管理员')
    return dict(ok=True)


@router.get('/session')
def session_get(session_id: str=Header('',alias='X-CNC-Session')):
    session=auth.get_session(session_id)
    return dict(ok=True,session=session) if session else dict(ok=False,code='SESSION_INVALID',message='会话已超时或失效，请重新登录并核查未确认提交')


@router.post('/logout')
def logout(payload:dict=Body(...)):
    auth.logout(payload.get('session_id'))
    return dict(ok=True)


@router.post('/session/scope')
def select_scope(payload:dict=Body(...)):
    try: session=auth.select_scope(payload.get('session_id'),payload)
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))
    if not session: return dict(ok=False,code='SESSION_INVALID',message='请重新登录')
    return dict(ok=True,session=session)


@router.get('/tasks/status')
def task_status(unit_code:str='',session_id:str=Header('',alias='X-CNC-Session')):
    from backend.services.task_catalog import task_status
    try: auth.require_access(session_id,unit_code,action='refresh')
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))
    from backend.services.automatic_tasks import public_status
    return dict(task_status(unit_code),ok=True,automatic_collection=public_status(unit_code))


@router.post('/tasks/refresh')
def task_refresh(payload:dict=Body(...)):
    from backend.services.task_catalog import refresh_unit_tasks
    try: return refresh_unit_tasks(payload.get('unit_code'),'manual',payload.get('session_id'))
    except auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))


@router.get("/teams")
def teams_list():
    """GET /api/teams → 登录卡片用班组列表（不含口令哈希）。"""
    with database.get_db("report") as conn:
        rows = conn.execute("SELECT id, name, position FROM teams ORDER BY position").fetchall()
    return {"ok": True, "teams": [{"id": r["id"], "name": r["name"], "position": r["position"]} for r in rows]}
