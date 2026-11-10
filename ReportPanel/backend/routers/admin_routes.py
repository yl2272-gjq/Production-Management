"""
管理路由（前缀 /api/admin）。

口令约定（见 backend/API.md）：
- POST/PUT：body 带 admin_pwd 字段；GET：?admin_pwd= 查询参数。
- 每个接口服务端重验口令；失败统一 {"ok": False, "code": "AUTH_FAILED", "message": "管理口令错误"}。
"""

from fastapi import APIRouter, Body, Header
from fastapi.responses import JSONResponse

from backend.services import admin as admin_service
from backend import auth as account_auth
import sqlite3

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get('/publication-status')
def publication_status(admin_pwd: str = Header('',alias='X-CNC-Admin'), session_id: str = Header('',alias='X-CNC-Session')):
    denied=_guarded(session_id or admin_pwd)
    if denied: return denied
    from backend.services.publication import UNITS,get_publication_status,root_path
    from backend.services.backup import daily_status
    return dict(ok=True,root=root_path(),units={u:get_publication_status(u) for u in UNITS},daily_backup=daily_status())


@router.post('/publish')
def publish(payload: dict = Body(...)):
    denied=_guarded(payload.get('session_id') or payload.get('admin_pwd'))
    if denied: return denied
    from backend.services.publication import UNITS,publish_now
    unit=payload.get('unit_code')
    if unit not in UNITS: return dict(ok=False,code='UNIT_INVALID',message='未知发布单位')
    return publish_now(unit)


@router.get('/recovery')
def recovery_list(admin_pwd: str = Header('',alias='X-CNC-Admin'), session_id: str = Header('',alias='X-CNC-Session')):
    denied=_guarded(session_id or admin_pwd)
    if denied: return denied
    import os,json,zipfile
    from backend.runtime_config import get_config,require_isolated_path
    root=require_isolated_path(get_config()['backup_dir'],get_config());packages=[]
    if os.path.isdir(root):
        for filename in sorted(os.listdir(root),reverse=True):
            if not filename.endswith('.zip'): continue
            try:
                with zipfile.ZipFile(os.path.join(root,filename)) as pack: meta=json.loads(pack.read('manifest.json'))
                if meta.get('module')=='ReportPanel':
                    packages.append(dict(filename=filename,created_at=meta['created_at'],data_schema_version=meta['data_schema_version']))
            except (ValueError,OSError,KeyError,zipfile.BadZipFile): continue
    return dict(ok=True,backup_dir=root,packages=packages)


@router.post('/recovery/create')
def recovery_create(payload: dict = Body(...)):
    denied=_guarded(payload.get('session_id') or payload.get('admin_pwd'))
    if denied: return denied
    import os
    from uuid import uuid4
    from backend.runtime_config import get_config
    from backend.services.restore import create_recovery_package
    try: return create_recovery_package(os.path.join(get_config()['backup_dir'],'manual-'+uuid4().hex+'.zip'))
    except (ValueError,OSError,sqlite3.Error) as exc: return dict(ok=False,message=str(exc))


@router.get('/recovery/reconciliation')
def recovery_reconciliation(admin_pwd: str = Header('',alias='X-CNC-Admin'), session_id: str = Header('',alias='X-CNC-Session')):
    denied=_guarded(session_id or admin_pwd)
    if denied:return denied
    from backend.services.restore import reconciliation_status
    return dict(ok=True,reconciliation=reconciliation_status())


@router.post('/recovery/reconciliation')
def recovery_reconciliation_confirm(payload: dict = Body(...)):
    denied=_guarded(payload.get('session_id') or payload.get('admin_pwd'))
    if denied:return denied
    from backend.services.restore import confirm_reconciliation
    session=account_auth.get_session(payload.get('session_id') or payload.get('admin_pwd'))
    actor=session['username'] if session else '本机管理口令核对'
    try:return confirm_reconciliation(payload.get('token'),actor,payload.get('reason'))
    except (ValueError,OSError,sqlite3.Error) as exc:return dict(ok=False,message=str(exc))


@router.post('/recovery/requests/close')
def recovery_close_request(payload: dict = Body(...)):
    credential=payload.get('session_id') or payload.get('admin_pwd');denied=_guarded(credential)
    if denied:return denied
    from backend.services.restore import close_recovery_request
    session=account_auth.get_session(credential)
    actor=session['username'] if session else '本机管理口令核对'
    try:return close_recovery_request(payload.get('request_id'),actor,payload.get('reason'))
    except (ValueError,OSError,sqlite3.Error) as exc:return dict(ok=False,message=str(exc))


@router.post('/recovery/restore')
def recovery_restore(payload: dict = Body(...)):
    denied=_guarded(payload.get('session_id') or payload.get('admin_pwd'))
    if denied: return denied
    import os
    from backend.runtime_config import get_config
    from backend.services.restore import restore_recovery_package
    name=payload.get('filename');root=os.path.realpath(get_config()['backup_dir'])
    if not isinstance(name,str) or '/' in name or '\\' in name or ':' in name or not name.endswith('.zip'):
        return dict(ok=False,message='恢复只能选择本实例备份目录内的完整包')
    path=os.path.realpath(os.path.join(root,name))
    if os.path.dirname(path)!=root: return dict(ok=False,message='恢复包路径越界')
    return restore_recovery_package(path)


@router.get('/accounts')
def accounts_get(session_id:str=Header('',alias='X-CNC-Session'),admin_pwd:str=Header('',alias='X-CNC-Admin')):
    denied=_guarded(session_id or admin_pwd)
    return denied or dict(ok=True,accounts=account_auth.list_accounts())


@router.post('/accounts')
def accounts_save(payload:dict=Body(...)):
    credential=payload.get('session_id') or payload.get('admin_pwd')
    session=account_auth.get_session(credential)
    if session is None:
        # Historical non-production fixtures only; a revoked session cannot
        # fall through to local maintenance after a successful session guard.
        denied=_guarded(credential)
        if denied: return denied
    else:
        session['session_id']=credential
    try: return dict(ok=True,account=account_auth.save_account(payload,session))
    except account_auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))
    except (ValueError,sqlite3.IntegrityError) as exc:
        return dict(ok=False,code='INVALID_ACCOUNT',message=str(exc))


@router.post('/accounts/password-reset')
def accounts_password_reset(payload:dict=Body(...)):
    credential = payload.get('session_id') or payload.get('admin_pwd')
    try:
        session = account_auth.require_access(credential,action='accounts')
        session['session_id'] = credential
        return account_auth.reset_password(session,payload.get('account_id'),payload.get('new_password'))
    except account_auth.AccessDenied as exc:
        return JSONResponse(status_code=403,content=dict(ok=False,code='ACCESS_DENIED',message=str(exc)))
    except (ValueError,sqlite3.IntegrityError) as exc:
        return dict(ok=False,code='INVALID_ACCOUNT',message=str(exc))


def _guarded(pwd):
    """返回 None 表示通过，否则返回错误结构。"""
    return admin_service.guard(pwd)


# ── 口令门禁 ────────────────────────────────────────

@router.post("/auth")
def auth(payload: dict = Body(...)):
    """POST /api/admin/auth {pwd} → 校验管理口令（设置页解锁）。"""
    return admin_service.auth_admin((payload or {}).get("pwd"))


# ── 设置 ────────────────────────────────────────────

@router.get("/settings")
def settings_get(admin_pwd: str = Header('',alias='X-CNC-Admin')):
    denied = _guarded(admin_pwd)
    if denied:
        return denied
    return admin_service.get_settings()


@router.put("/settings")
def settings_put(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.put_settings(payload)


# ── 手动拉取 / 同步状态 ──────────────────────────────

@router.post("/pull")
def pull(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.do_pull(payload.get('session_id') or payload.get('admin_pwd'))


@router.get("/sync-status")
def sync_status(admin_pwd: str = Header('',alias='X-CNC-Admin')):
    denied = _guarded(admin_pwd)
    if denied:
        return denied
    return admin_service.sync_status()


# ── 映射管理 ────────────────────────────────────────

@router.get("/mappings")
def mappings(admin_pwd: str = Header('',alias='X-CNC-Admin')):
    denied = _guarded(admin_pwd)
    if denied:
        return denied
    return admin_service.list_mappings()


@router.post("/mapping/confirm")
def mapping_confirm(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.confirm_mapping(payload.get("mapping_id"))


@router.post("/mapping/assign")
def mapping_assign(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.assign_mapping(
        payload.get("mapping_id"), payload.get("task_id"), payload.get("operation_id")
    )


@router.post("/mapping/skip")
def mapping_skip(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.skip_mapping(payload.get("mapping_id"))


# ── 排产快照下拉数据 ─────────────────────────────────

@router.get("/snapshot/tasks")
def snapshot_tasks(admin_pwd: str = Header('',alias='X-CNC-Admin')):
    denied = _guarded(admin_pwd)
    if denied:
        return denied
    return admin_service.snapshot_tasks()


@router.get("/snapshot/operations")
def snapshot_operations(admin_pwd: str = Header('',alias='X-CNC-Admin'), task_id: str = ""):
    denied = _guarded(admin_pwd)
    if denied:
        return denied
    return admin_service.snapshot_operations(task_id)


# ── 班组 / 管理口令 ──────────────────────────────────

@router.put("/teams")
def teams_put(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.update_teams(payload)


@router.put("/pwd")
def pwd_put(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.change_admin_pwd(payload.get("new_pwd"))


# ── 报工撤销（管理员） ───────────────────────────────

@router.get("/undo")
def undo_list(admin_pwd: str = Header('',alias='X-CNC-Admin'), date: str = "", team: str = ""):
    denied = _guarded(admin_pwd)
    if denied:
        return denied
    return admin_service.undo_list(date, team)


@router.post("/undo")
def undo_post(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.undo_record(payload.get("kind"), payload.get("record_id"))


# ── 重置 ────────────────────────────────────────────

@router.post("/reset")
def reset(payload: dict = Body(...)):
    payload = payload or {}
    denied = _guarded(payload.get("admin_pwd"))
    if denied:
        return denied
    return admin_service.reset_all()
