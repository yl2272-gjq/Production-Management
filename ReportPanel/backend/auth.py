"""Explicit server identities and salted passwords; sessions die on restart/logout."""
import hashlib
import hmac
import json
import os
import uuid
import time
from copy import deepcopy
from collections import OrderedDict

import backend.database as database
from backend.utils import sha256_hex, now_str
from backend.runtime_config import get_config

SESSIONS = {}
# Issuance evidence is not a live session and cannot authorize writes. Bounded
# memory deliberately fails closed after eviction, restart or another restore.
SESSION_PROOFS = OrderedDict()
SESSION_PROOF_LIMIT = 4096
UNITS = ('JJ', 'HGX', 'PQ', 'CG', 'ZL')
SESSION_IDLE_SECONDS = 2 * 60 * 60
SESSION_MAX_SECONDS = 12 * 60 * 60

class AccessDenied(ValueError):
    pass

class PasswordChangeRequired(ValueError):
    pass

def hash_password(password):
    salt = os.urandom(16).hex()
    iterations = 260000
    value = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), iterations).hex()
    return 'pbkdf2_sha256$%d$%s$%s' % (iterations, salt, value)

def verify_password(password, encoded):
    try:
        algorithm, rounds, salt, expected = encoded.split('$')
        if algorithm != 'pbkdf2_sha256' or not 100000 <= int(rounds) <= 2000000:
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), int(rounds)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, AttributeError):
        return False

def validate_scopes(scopes, role):
    if not isinstance(scopes, list) or (not scopes and role != 'admin'):
        raise ValueError('请配置单位、模式、班组和更正范围')
    seen = set()
    result = []
    for scope in scopes:
        if not isinstance(scope, dict): raise ValueError('无效权限')
        unit, mode, team, correction = [scope.get(k) for k in ('unit_code','mode','team_id','correction_scope')]
        if (unit not in UNITS or mode not in (('direct',) if unit in ('CG','ZL') else ('production','quality'))
                or not isinstance(team,str) or not team.strip() or correction not in ('none','team','unit')):
            raise ValueError('单位、模式、班组或更正范围无效')
        if correction == 'unit' and mode != 'quality' and role != 'admin':
            raise ValueError('生产及部门登记只允许本组更正')
        key = (unit, mode, team)
        if key in seen: raise ValueError('重复权限')
        seen.add(key)
        result.append(dict(unit_code=unit, mode=mode, team_id=team, correction_scope=correction))
    return result

def save_account(payload, session=None):
    # Password work never occupies the business boundary.
    password = payload.get('password')
    if password and (not isinstance(password, str) or len(password) < 8):
        raise ValueError('新密码至少8个字符')
    hashed = hash_password(password) if password else None
    with database.BUSINESS_LOCK, database.IDENTITY_LOCK:
        try:
            if session is not None: _current_admin(session)
            return _save_account(payload, hashed, session)
        except database.sqlite3.Error as exc:
            exc.code = 'persistence_failed'
            raise


def _account_audit(conn, account_id, action, actor=None):
    actor = actor or {}
    conn.execute('INSERT INTO account_audit(account_id,action,actor_account_id,actor_username,at) VALUES (?,?,?,?,?)',
        (account_id,action,actor.get('account_id'),actor.get('username') or '本机维护',now_str()))


def _revoke_account_sessions(account_id):
    for sid, session in list(SESSIONS.items()):
        if session.get('account_id') == account_id: SESSIONS.pop(sid,None)


def _current_admin(session):
    _require_snapshot_access(session,action='accounts')
    if session.get('session_id') and not get_session(session['session_id']):
        raise AccessDenied('登录已失效，请重新登录')
    with database.identity_conn() as conn:
        current = conn.execute('SELECT role,enabled,revision FROM accounts WHERE id=?', (session.get('account_id'),)).fetchone()
    if not current or not current['enabled'] or current['role'] != 'admin' or current['revision'] != session.get('revision'):
        raise AccessDenied('登录已失效，请重新登录')


def reset_password(session, account_id, new_password):
    _require_snapshot_access(session,action='accounts')
    if type(account_id) is not int or account_id < 1: raise ValueError('账号不存在')
    if account_id == session.get('account_id'): raise ValueError('不能重置自己的密码')
    if not isinstance(new_password,str) or len(new_password) < 8: raise ValueError('新密码至少8个字符')
    hashed = hash_password(new_password)
    with database.BUSINESS_LOCK, database.IDENTITY_LOCK:
        _current_admin(session)
        with database.get_db('report') as conn:
            conn.execute('BEGIN IMMEDIATE')
            target = conn.execute('SELECT id FROM accounts WHERE id=?', (account_id,)).fetchone()
            if not target: raise ValueError('账号不存在')
            if target['id'] == session['account_id']: raise ValueError('不能重置自己的密码')
            conn.execute('UPDATE accounts SET pwd_hash=?,must_change_password=1,revision=revision+1 WHERE id=?',
                (hashed,target['id']))
            _account_audit(conn,target['id'],'password_reset',session)
        _revoke_account_sessions(target['id'])
    return dict(ok=True)


def change_password(username, old_pwd, new_pwd):
    if (not isinstance(username,str) or not isinstance(old_pwd,str) or not isinstance(new_pwd,str)
            or len(new_pwd) < 8 or new_pwd == old_pwd): return False
    with database.BUSINESS_LOCK, database.IDENTITY_LOCK, database.identity_conn() as conn:
        row = conn.execute('SELECT * FROM accounts WHERE username=?', (username,)).fetchone()
        epoch = database.DATA_EPOCH
    if not row or not row['enabled'] or not row['must_change_password'] or not verify_password(old_pwd,row['pwd_hash']):
        return False
    hashed = hash_password(new_pwd)
    with database.BUSINESS_LOCK, database.IDENTITY_LOCK:
        with database.get_db('report') as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('SELECT * FROM accounts WHERE id=?', (row['id'],)).fetchone()
            if (epoch != database.DATA_EPOCH or not current or not current['enabled'] or not current['must_change_password']
                    or current['revision'] != row['revision'] or current['pwd_hash'] != row['pwd_hash']): return False
            conn.execute('UPDATE accounts SET pwd_hash=?,must_change_password=0,password_changed_at=?,revision=revision+1 WHERE id=?',
                (hashed,now_str(),row['id']))
            _account_audit(conn,row['id'],'password_changed',dict(account_id=row['id'],username=row['username']))
        _revoke_account_sessions(row['id'])
    return True


def _save_account(payload, hashed, session=None):
    username = payload.get('username')
    role = payload.get('role','operator')
    if not isinstance(username,str) or not username.strip() or role not in ('operator','admin'):
        raise ValueError('账号名称或角色无效')
    scopes = validate_scopes(payload.get('scopes'),role)
    personnel = payload.get('personnel_unit','')
    if personnel and personnel not in UNITS: raise ValueError('人事单位无效')
    if type(payload.get('enabled',True)) is not bool: raise ValueError('启用状态无效')
    enabled = int(payload.get('enabled',True))
    with database.get_db('report') as conn:
        conn.execute('BEGIN IMMEDIATE')
        old = conn.execute('SELECT * FROM accounts WHERE id=?',(payload.get('id'),)).fetchone()
        password = payload.get('password')
        if not old and (not isinstance(password,str) or len(password)<8): raise ValueError('新密码至少8个字符')
        if password and (not isinstance(password,str) or len(password)<8): raise ValueError('新密码至少8个字符')
        hashed = hashed if password else old['pwd_hash']
        if old:
            if password and session and old['id'] == session.get('account_id'):
                raise ValueError('不能重置自己的密码')
            if old['role']=='admin' and (not enabled or role!='admin') and conn.execute("SELECT COUNT(*) FROM accounts WHERE role='admin' AND enabled=1").fetchone()[0] <= 1:
                raise ValueError('不能停用最后一个管理员')
            conn.execute('UPDATE accounts SET username=?,pwd_hash=?,personnel_unit=?,role=?,enabled=?,scopes_json=?,must_change_password=?,revision=revision+1 WHERE id=?',
                (username.strip(),hashed,personnel,role,enabled,json.dumps(scopes,ensure_ascii=False),1 if password else old['must_change_password'],old['id']))
            aid = old['id']
            if password: _account_audit(conn,aid,'password_reset',session)
        else:
            if payload.get('id') is not None: raise ValueError('账号不存在')
            aid = conn.execute('INSERT INTO accounts(username,pwd_hash,personnel_unit,role,enabled,scopes_json,must_change_password) VALUES (?,?,?,?,?,?,1)',
                (username.strip(),hashed,personnel,role,enabled,json.dumps(scopes,ensure_ascii=False))).lastrowid
            _account_audit(conn,aid,'account_created',session)
        changed_units={s['unit_code'] for s in scopes}
        if old: changed_units.update(s['unit_code'] for s in json.loads(old['scopes_json']))
        from backend.services.coverage import reconcile
        for unit in changed_units:
            reconcile(conn,unit,'account_transition')
            database.mark_publication(conn,unit)
    from backend.services.publication import request_publication
    for unit in changed_units: request_publication(unit)
    _revoke_account_sessions(aid)
    return next(a for a in list_accounts() if a['id']==aid)

def list_accounts():
    with database.get_db('report') as conn:
        rows = conn.execute('SELECT id,username,personnel_unit,role,enabled,scopes_json,must_change_password FROM accounts ORDER BY id').fetchall()
    return [dict(id=r['id'],username=r['username'],personnel_unit=r['personnel_unit'],role=r['role'],enabled=bool(r['enabled']),scopes=json.loads(r['scopes_json']),must_change_password=bool(r['must_change_password'])) for r in rows]

def login(username, pwd, previous_session_id=None):
    if not isinstance(username,str) or not isinstance(pwd,str): return None
    with database.BUSINESS_LOCK, database.IDENTITY_LOCK, database.identity_conn() as conn:
        row = conn.execute('SELECT * FROM accounts WHERE username=?',(username,)).fetchone()
        old = conn.execute('SELECT * FROM teams WHERE name=?',(username,)).fetchone() if not row else None
    if row and (not row['enabled'] or not verify_password(pwd, row['pwd_hash'])):
        return None
    with database.BUSINESS_LOCK, database.IDENTITY_LOCK, database.identity_conn() as conn:
        if row:
            current = conn.execute('SELECT * FROM accounts WHERE id=?', (row['id'],)).fetchone()
            if not current or not current['enabled'] or current['revision'] != row['revision'] or current['pwd_hash'] != row['pwd_hash']:
                return None
            if current['must_change_password']: raise PasswordChangeRequired('首次登录请先修改密码')
            scopes = json.loads(row['scopes_json'])
            session = dict(account_id=row['id'],username=row['username'],role=row['role'],
                revision=row['revision'],scopes=scopes,personnel_unit=row['personnel_unit'],legacy=False,
                position=0,login_at=now_str())
            session.update(scopes[0] if scopes else dict(unit_code=None,mode=None,team_id='管理员',correction_scope='unit'))
            session['team'] = session['team_id']
        else:
            # Historical tests only. Production cannot authenticate by team position/demo passwords.
            if get_config()['env']=='production': return None
            if not old or not hmac.compare_digest(old['pwd_hash'],sha256_hex(pwd or '')): return None
            session = dict(team=old['name'],team_id=old['name'],position=old['position'],login_at=now_str(),
                mode='quality' if old['position']==3 else 'production',unit_code='JJ',role='operator',
                scopes=[],legacy=True,correction_scope='none',username=old['name'])
        sid = uuid.uuid4().hex
        session.update(created_at=time.monotonic(), last_seen=time.monotonic())
        SESSION_PROOFS[sid] = dict(epoch=database.DATA_EPOCH, database=database.REPORT_DB_PATH,
            account_id=session.get('account_id'), username=session.get('username'),
            scopes=deepcopy(session.get('scopes') or [session]))
        while len(SESSION_PROOFS) > SESSION_PROOF_LIMIT:
            SESSION_PROOFS.popitem(last=False)
        if isinstance(previous_session_id, str): SESSIONS.pop(previous_session_id, None)
        SESSIONS[sid] = session
        return sid


def session_issuance_proof(session_id):
    """Caller holds BUSINESS_LOCK; client timestamps/epochs never enter proof."""
    proof = SESSION_PROOFS.get(session_id) if isinstance(session_id, str) else None
    if proof and proof['epoch'] == database.DATA_EPOCH and proof['database'] == database.REPORT_DB_PATH:
        return deepcopy(proof)
    return None

@database.serialized
def get_session(session_id):
    session = SESSIONS.get(session_id) if isinstance(session_id,str) else None
    if session and (time.monotonic()-session.get('last_seen',0) >= SESSION_IDLE_SECONDS or
                    time.monotonic()-session.get('created_at',0) >= SESSION_MAX_SECONDS):
        SESSIONS.pop(session_id, None)
        return None
    if session and not session.get('legacy'):
        with database.identity_conn() as conn:
            account = conn.execute('SELECT enabled,revision FROM accounts WHERE id=?',(session['account_id'],)).fetchone()
        if not account or not account['enabled'] or account['revision'] != session['revision']:
            SESSIONS.pop(session_id,None); return None
    if session:
        session['last_seen'] = time.monotonic()
    return deepcopy(session) if session else None

@database.serialized
def logout(session_id):
    if isinstance(session_id,str): SESSIONS.pop(session_id,None)


@database.serialized
def select_scope(session_id, payload):
    session = get_session(session_id)
    if not session: return None
    scope = next((s for s in session.get('scopes',[]) if all(s[k] == payload.get(k)
        for k in ('unit_code','mode','team_id'))), None)
    if scope is None: raise AccessDenied('无授权工作界面')
    replacement = dict(session, **scope)
    replacement['team'] = scope['team_id']
    SESSIONS[session_id] = replacement
    return deepcopy(replacement)

def is_qc_team(session):
    return bool(session) and session.get('mode')=='quality'

def require_access(session_id, unit_code=None, mode=None, team_id=None, action='scan'):
    session = get_session(session_id)
    return _require_snapshot_access(session,unit_code,mode,team_id,action)


def _require_snapshot_access(session, unit_code=None, mode=None, team_id=None, action='scan'):
    """Use only a snapshot authenticated inside the caller's BUSINESS_LOCK."""
    if not session: raise AccessDenied('登录已失效，请重新登录')
    if action in ('accounts','admin'):
        if session.get('role')!='admin': raise AccessDenied('需要管理员账号')
        return dict(session)
    if action=='refresh':
        if session.get('role')=='admin' or any(s['unit_code']==unit_code for s in session.get('scopes',[])):
            return dict(session)
        raise AccessDenied('无权采集该单位')
    if (unit_code is not None and unit_code!=session.get('unit_code')) or (mode is not None and mode!=session.get('mode')) or (team_id is not None and team_id!=session.get('team_id')):
        raise AccessDenied('当前账号无权在此单位或班组登记')
    if action=='correct' and session.get('correction_scope')=='none': raise AccessDenied('无更正权限')
    return dict(session)


def verify_request_intent(session, identity):
    """Compare intent against the one authenticated snapshot inside BUSINESS_LOCK."""
    fields=('unit_code','mode','team_id')
    unscoped_admin=session.get('role')=='admin' and session.get('unit_code') is None and session.get('mode') is None
    if not isinstance(identity,dict) or any(k not in identity for k in fields) or (
            not unscoped_admin and any(not isinstance(identity[k],str) or not identity[k] for k in fields)):
        raise AccessDenied('提交信息不完整，请刷新页面后核对上一笔')
    if any(identity[k]!=session.get(k) for k in fields):
        raise AccessDenied('登记单位或班组已切换，上一笔未保存；请切回原班组后核对')
