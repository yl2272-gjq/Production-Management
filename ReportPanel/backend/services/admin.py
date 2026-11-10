"""
管理接口业务逻辑：口令门禁、设置、手动拉取、同步状态、映射确认/指派/跳过、
排产快照下拉数据、班组/口令管理、报工撤销（管理员）、重置。

- 每个管理接口都服务端重验管理口令（前端「解锁」只是 UI 状态）。
- GET 接口用 ?admin_pwd= 查询参数，POST/PUT 接口 body 带 admin_pwd 字段。
- 管理员撤销不受「当班规则」限制；一律 voided=1 更新，绝不 DELETE（重置除外）。
"""

import os
import re
import sqlite3

import backend.auth as auth
import backend.database as database
from backend.services import mapping as mapping_service
from backend.utils import sha256_hex
from backend.runtime_config import ConfigError, require_isolated_path

# ── 口令门禁 ────────────────────────────────────────

def verify_admin_pwd(pwd):
    """服务端重验管理口令（sha256 与 app_settings.admin_pwd_hash 比对）。"""
    session=auth.get_session(pwd)
    if session: return session.get('role')=='admin'
    from backend.runtime_config import get_config
    if get_config()['env']=='production': return False
    stored = database.get_setting("admin_pwd_hash")
    return bool(stored) and sha256_hex(pwd or "") == stored


def deny():
    return {"ok": False, "code": "AUTH_FAILED", "message": "管理口令错误"}


def guard(pwd):
    """返回 None 表示通过，否则返回错误响应结构。"""
    return None if verify_admin_pwd(pwd) else deny()


def auth_admin(pwd):
    """POST /api/admin/auth {pwd} → 管理口令校验（解锁门）。"""
    if verify_admin_pwd(pwd):
        return {"ok": True}
    return deny()


# ── 设置 ────────────────────────────────────────────

SETTING_KEYS = (
    "path_scheduler_backup", "path_mapping_file",
    "path_report_output", "path_qc_output", "auto_pull_time", "task_publication_root", "actual_publication_root",
)


def get_settings():
    from backend.runtime_config import get_config
    settings={k:database.get_setting(k,'') for k in SETTING_KEYS}
    settings['task_publication_root']=settings['task_publication_root'] or get_config()['share_root']
    settings['actual_publication_root']=settings['actual_publication_root'] or get_config()['share_root']
    return dict(ok=True,settings=settings)


def put_settings(payload):
    auto_pull_time = (payload.get("auto_pull_time") or "").strip()
    if 'auto_pull_time' in payload and not re.match(r"^\d{2}:\d{2}$", auto_pull_time):
        return {"ok": False, "code": "INVALID_TIME", "message": "自动拉取时间格式应为 HH:MM"}
    values = {key: (payload.get(key) or "").strip()
              for key in SETTING_KEYS if key != "auto_pull_time" and key in payload}
    try:
        if database._RUNTIME:
            for value in values.values():
                if value:
                    require_isolated_path(value, database._RUNTIME)
    except ConfigError as exc:
        return {"ok": False, "code": "INVALID_PATH", "message": str(exc)}
    with database.get_db('report') as conn:
        for key,value in values.items():
            conn.execute('INSERT OR REPLACE INTO app_settings(key,value) VALUES (?,?)',(key,value))
        if 'auto_pull_time' in payload:
            conn.execute('INSERT OR REPLACE INTO app_settings(key,value) VALUES (?,?)',('auto_pull_time',auto_pull_time))
        if 'actual_publication_root' in values:
            for unit in auth.UNITS: database.mark_publication(conn,unit)
    if 'actual_publication_root' in values:
        from backend.services.publication import request_publication
        for unit in auth.UNITS: request_publication(unit)
    return get_settings()


# ── 手动拉取 ────────────────────────────────────────

def do_pull(session_id=None):
    """排产副本 + 映射导入，两步独立；都失败 → PULL_FAILED。"""
    from backend.services.task_catalog import refresh_unit_tasks
    try: auth.require_access(session_id,action='admin')
    except auth.AccessDenied as exc: return dict(ok=False,code='AUTH_FAILED',message=str(exc))
    from backend.services.automatic_tasks import manual_all
    statuses=manual_all()
    if statuses is None:statuses={unit:refresh_unit_tasks(unit,'manual',session_id) for unit in auth.UNITS}
    return dict(ok=all(s['ok'] for s in statuses.values()),units=statuses)


# ── 同步状态 ────────────────────────────────────────

def sync_status():
    from backend.services.task_catalog import task_status
    def latest(db_key, kind):
        with database.get_db(db_key) as conn:
            row = conn.execute(
                "SELECT ts, ok, target, detail FROM sync_log WHERE kind = ? "
                "ORDER BY id DESC LIMIT 1",
                (kind,),
            ).fetchone()
        if row is None:
            return None
        return {"ts": row["ts"], "ok": 1 if row["ok"] else 0,
                "target": row["target"], "detail": row["detail"]}

    return {
        "ok": True,
        "last_backup_report": latest("report", "backup"),
        "last_backup_qc": latest("qc", "backup"),
        "last_pull": latest("report", "pull"),
        "task_sources": [task_status(unit) for unit in auth.UNITS],
    }


# ── 映射管理 ────────────────────────────────────────

def list_mappings():
    """全部映射行 + 待确认计数（verified=0）。"""
    with database.get_db("report") as conn:
        rows = conn.execute("SELECT * FROM op_mapping ORDER BY id").fetchall()
        pending = conn.execute(
            "SELECT COUNT(*) FROM op_mapping WHERE verified = 0"
        ).fetchone()[0]
    mappings = []
    for row in rows:
        mappings.append({
            "id": row["id"],
            "production_order_code": row["production_order_code"],
            "working_procedure_code": row["working_procedure_code"],
            "kind": row["kind"],
            "verified": row["verified"],
            "task_id": row["task_id"],
            "operation_id": row["operation_id"],
            "task_no": row["task_no"],
            "drawing_no": row["drawing_no"],
            "part_name": row["part_name"],
            "op_no": row["op_no"],
            "op_name": row["op_name"],
            "qty": row["qty"],
            "machine_no": row["machine_no"],
            "start_time": row["start_time"],
            "end_time": row["end_time"],
            "match_level": row["match_level"],
            "warning": row["warning"],
            "frozen": 1 if row["frozen"] else 0,
        })
    return {"ok": True, "pending": pending, "mappings": mappings}


def _get_mapping(mapping_id):
    with database.get_db("report") as conn:
        return conn.execute("SELECT * FROM op_mapping WHERE id = ?", (mapping_id,)).fetchone()


def _set_verified(mapping_id, verified, extra=None):
    with database.get_db("report") as conn:
        row = conn.execute("SELECT id FROM op_mapping WHERE id = ?", (mapping_id,)).fetchone()
        if row is None:
            return {"ok": False, "code": "NOT_FOUND", "message": "工序映射不存在"}
        if conn.execute('SELECT source_kind FROM op_mapping WHERE id=?',(mapping_id,)).fetchone()[0]=='card':
            return dict(ok=False,code='SOURCE_MANAGED',message='正式卡归属及数量由CardParser确认，不能重新指派')
        if extra:
            conn.execute(
                "UPDATE op_mapping SET %s WHERE id = ?" % extra["sql"], extra["args"] + [mapping_id]
            )
        conn.execute("UPDATE op_mapping SET verified = ? WHERE id = ?", (verified, mapping_id))
    return {"ok": True, "mapping_id": mapping_id, "verified": verified}


def confirm_mapping(mapping_id):
    return _set_verified(mapping_id, 1)


def skip_mapping(mapping_id):
    return _set_verified(mapping_id, -1)


def assign_mapping(mapping_id, task_id, operation_id):
    """手动选工序：排产快照中必须存在该任务/工序 → 绑定 + 刷新快照 + verified=1。"""
    row = _get_mapping(mapping_id)
    if row is None:
        return {"ok": False, "code": "NOT_FOUND", "message": "工序映射不存在"}
    if row["kind"] != "machining":
        return {"ok": False, "code": "NOT_MACHINING", "message": "该码不是机加工序，不能指派"}
    if not os.path.isfile(database.db_path("snapshot")):
        return {"ok": False, "code": "NOT_FOUND",
                "message": "排产快照不存在，请先在设置页拉取数据"}
    try:
        with database.get_conn("snapshot") as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            op = conn.execute(
                "SELECT * FROM operations WHERE id = ?", (operation_id,)
            ).fetchone()
    except sqlite3.Error:
        task = op = None
    if task is None or op is None:
        return {"ok": False, "code": "NOT_FOUND",
                "message": "排产快照中找不到该任务/工序，请先拉取数据"}

    snap = mapping_service._snapshot_fields(task_id, operation_id, {}, {})
    extra = {
        "sql": ("task_id = ?, operation_id = ?, task_no = ?, drawing_no = ?, part_name = ?, "
                "op_no = ?, op_name = ?, qty = ?, machine_no = ?, start_time = ?, "
                "end_time = ?, frozen = ?"),
        "args": [task_id, operation_id, snap["task_no"], snap["drawing_no"], snap["part_name"],
                 snap["op_no"], snap["op_name"], snap["qty"], snap["machine_no"],
                 snap["start_time"], snap["end_time"], snap["frozen"]],
    }
    return _set_verified(mapping_id, 1, extra)


# ── 排产快照下拉数据 ─────────────────────────────────

def snapshot_tasks():
    if not os.path.isfile(database.db_path("snapshot")):
        return {"ok": True, "tasks": []}
    try:
        with database.get_db("snapshot") as conn:
            rows = conn.execute(
                "SELECT id, task_no, drawing_no, part_name, quantity, frozen "
                "FROM tasks ORDER BY id"
            ).fetchall()
    except sqlite3.Error:
        return {"ok": True, "tasks": []}
    return {"ok": True, "tasks": [
        {"id": r["id"], "task_no": r["task_no"], "drawing_no": r["drawing_no"],
         "part_name": r["part_name"], "quantity": r["quantity"],
         "frozen": 1 if r["frozen"] else 0}
        for r in rows
    ]}


def snapshot_operations(task_id):
    try:
        task_id = int(task_id)
    except (TypeError, ValueError):
        return {"ok": False, "code": "INVALID_TASK", "message": "任务编号无效"}
    if not os.path.isfile(database.db_path("snapshot")):
        return {"ok": True, "operations": []}
    try:
        with database.get_db("snapshot") as conn:
            rows = conn.execute(
                "SELECT id, op_no, op_content, quantity, machine_no, start_time, end_time "
                "FROM operations WHERE task_id = ? ORDER BY sort_order, id",
                (task_id,),
            ).fetchall()
    except sqlite3.Error:
        return {"ok": True, "operations": []}
    return {"ok": True, "operations": [
        {"id": r["id"], "op_no": r["op_no"], "op_content": r["op_content"],
         "quantity": r["quantity"], "machine_no": r["machine_no"],
         "start_time": r["start_time"], "end_time": r["end_time"]}
        for r in rows
    ]}


# ── 班组管理 ────────────────────────────────────────

def update_teams(payload):
    """改名 / 改口令（pwd 留空=不改）。name 去空格后不能为空。
    R#12：改名成功后同步更新内存会话中该班组的 team 名——已登录工位无需重新登录，
    后续报工记录写新名。"""
    teams = payload.get("teams")
    if not isinstance(teams, list) or not teams:
        return {"ok": False, "code": "INVALID_TEAM", "message": "班组列表不能为空"}
    renames = []
    with database.get_conn("report") as conn:
        try:
            for item in teams:
                team_id = item.get("id")
                row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
                if row is None:
                    conn.rollback()
                    return {"ok": False, "code": "NOT_FOUND", "message": "班组不存在"}
                name = (item.get("name") or "").strip()
                if not name:
                    conn.rollback()
                    return {"ok": False, "code": "INVALID_TEAM", "message": "班组名不能为空"}
                if name != row["name"]:
                    dup = conn.execute(
                        "SELECT id FROM teams WHERE name = ? AND id != ?", (name, team_id)
                    ).fetchone()
                    if dup is not None:
                        conn.rollback()
                        return {"ok": False, "code": "TEAM_NAME_EXISTS", "message": "班组名已存在"}
                pwd = (item.get("pwd") or "").strip()
                if pwd:
                    conn.execute(
                        "UPDATE teams SET name = ?, pwd_hash = ? WHERE id = ?",
                        (name, sha256_hex(pwd), team_id),
                    )
                else:
                    conn.execute("UPDATE teams SET name = ? WHERE id = ?", (name, team_id))
                if name != row["name"]:
                    renames.append((row["name"], name))
            rows = conn.execute("SELECT id, name, position FROM teams ORDER BY position").fetchall()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    for old_name, new_name in renames:
        for session in auth.SESSIONS.values():
            if session.get("team") == old_name:
                session["team"] = new_name
    return {"ok": True, "teams": [
        {"id": r["id"], "name": r["name"], "position": r["position"]} for r in rows
    ]}


def change_admin_pwd(new_pwd):
    new_pwd = (new_pwd or "").strip()
    if not new_pwd:
        return {"ok": False, "code": "INVALID_PWD", "message": "新口令不能为空"}
    database.set_setting("admin_pwd_hash", sha256_hex(new_pwd))
    return {"ok": True}


# ── 报工撤销（管理员） ───────────────────────────────

UNDO_TABLES = {"report": ("report", "operation_reports"), "qc": ("qc", "qc_reports")}


def undo_list(date, team):
    """两库合并撤销列表（含已撤销记录，voided 标记），可按日期 + 班组过滤。"""
    date = (date or "").strip()
    team = (team or "").strip()
    records = []
    for kind, (db_key, table) in UNDO_TABLES.items():
        sql = "SELECT * FROM %s WHERE card_op_id IS NULL" % table
        args = []
        if date:
            sql += " AND date(reported_at) = ?"
            args.append(date)
        if team:
            sql += " AND team = ?"
            args.append(team)
        sql += " ORDER BY reported_at DESC, id DESC"
        with database.get_db(db_key) as conn:
            rows = conn.execute(sql, args).fetchall()
        for row in rows:
            record = {
                "kind": kind, "id": row["id"], "mapping_id": row["mapping_id"],
                "task_id": row["task_id"], "task_no": row["task_no"],
                "drawing_no": row["drawing_no"], "part_name": row["part_name"],
                "op_no": row["op_no"], "op_name": row["op_name"],
                "team": row["team"], "reported_at": row["reported_at"],
                "voided": 1 if row["voided"] else 0,
                "card_op_id": row['card_op_id'],
            }
            if kind == "qc":
                record["qualified_qty"] = row["qualified_qty"]
                record["rejected_qty"] = row["rejected_qty"]
            else:
                record["quantity"] = row["quantity"]
            records.append(record)
    records.sort(key=lambda r: (r["reported_at"], r["id"]), reverse=True)
    return {"ok": True, "records": records}


def undo_record(kind, record_id):
    """管理员撤销任意记录：不受班组/当班限制。"""
    if kind not in UNDO_TABLES:
        return {"ok": False, "code": "INVALID_KIND", "message": "无效的记录类型"}
    db_key, table = UNDO_TABLES[kind]
    with database.get_conn(db_key) as conn:
        row = conn.execute("SELECT * FROM %s WHERE id = ?" % table, (record_id,)).fetchone()
        if row is None:
            return {"ok": False, "code": "NOT_FOUND", "message": "记录不存在"}
        if row['card_op_id']:
            return dict(ok=False, code='CORRECTION_REQUIRED', message='正式卡记录请通过有原因与版本的更正操作撤销')
        if row["voided"]:
            return {"ok": False, "code": "ALREADY_VOIDED", "message": "该记录已撤销"}
        conn.execute("UPDATE %s SET voided = 1 WHERE id = ?" % table, (record_id,))
        conn.commit()

    from backend.services import backup

    backup.enqueue_backup(kind)
    return {"ok": True, "voided": record_id}


# ── 重置 ────────────────────────────────────────────

def reset_all():
    """清空交检/检验记录 + 两库 sync_log；保留映射/班组/设置。
    删除完成后触发热备份（与报工/撤销同款），共享盘副本同步为清空后的状态，
    避免看板拉到陈旧记录。"""
    for key, table in UNDO_TABLES.values():
        with database.get_db(key) as conn:
            if conn.execute('SELECT 1 FROM '+table+' WHERE card_op_id IS NOT NULL LIMIT 1').fetchone():
                return dict(ok=False, code='HISTORY_PROTECTED', message='存在正式卡登记，禁止清空历史；请使用有留痕的更正')
    cleared = {}
    with database.get_db("report") as conn:
        # A formal submit racing with the preflight must never be hard-deleted.
        cleared["report_records"] = conn.execute("DELETE FROM operation_reports WHERE card_op_id IS NULL").rowcount
        cleared["report_sync_log"] = conn.execute("DELETE FROM sync_log").rowcount
    with database.get_db("qc") as conn:
        cleared["qc_records"] = conn.execute("DELETE FROM qc_reports WHERE card_op_id IS NULL").rowcount
        cleared["qc_sync_log"] = conn.execute("DELETE FROM sync_log").rowcount

    from backend.services import backup

    backup.enqueue_backup("report")
    backup.enqueue_backup("qc")
    return {"ok": True, "cleared": cleared}
