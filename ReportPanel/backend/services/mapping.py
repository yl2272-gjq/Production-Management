"""
映射导入与排产副本拉取（手动拉取 / 每日自动拉取共用）。

- pull_scheduler_copy()：从 path_scheduler_backup 挑最新 scheduler_*.db 原子复制到
  data/scheduler_snapshot.db（先临时文件 → 校验 → os.replace），失败保留旧副本。
- import_mapping_file()：读映射 JSON（契约①，CardParser 产出格式）→ op_mapping upsert
  （按 production_order_code + working_procedure_code）。
  快照字段从排产库副本 tasks/operations 表读取填充，取不到回退 JSON 码条。
  重复导入保留已 verified=1 的行（一次确认永久生效），仅刷新快照字段；
  不删除 JSON 中消失的行。
"""

import glob
import json
import os
import shutil
import sqlite3

import backend.database as database
from backend.services import sync as sync_service


def pull_all():
    """完整拉取：排产副本 + 映射导入（两步独立，任一失败不影响另一）。"""
    scheduler = pull_scheduler_copy()
    mapping = import_mapping_file()
    return {"scheduler": scheduler, "mapping": mapping}


# ── 排产副本拉取 ─────────────────────────────────────

def pull_scheduler_copy():
    """挑最新 scheduler_*.db 原子复制到本地快照。"""
    src_dir = database.get_setting("path_scheduler_backup") or ""
    if not src_dir or not os.path.isdir(src_dir):
        return _fail("pull", "report", src_dir, "排产备份目录不可用或未配置")
    files = glob.glob(os.path.join(src_dir, "scheduler_*.db"))
    if not files:
        return _fail("pull", "report", src_dir, "排产备份目录中无 scheduler_*.db 文件")
    latest = sorted(files, key=lambda f: (os.path.getmtime(f), f))[-1]

    tmp_path = database.SCHEDULER_SNAPSHOT_PATH + ".tmp"
    try:
        shutil.copyfile(latest, tmp_path)
        database.verify_sqlite_file(tmp_path)
        os.replace(tmp_path, database.SCHEDULER_SNAPSHOT_PATH)
        _drop_sidecars(database.SCHEDULER_SNAPSHOT_PATH)
    except (OSError, sqlite3.Error) as e:
        if os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return _fail("pull", "report", src_dir, "复制/校验排产副本失败: %s" % e)

    sync_service.add_sync_log(
        "report", "pull", src_dir, True, "排产副本已更新: %s" % os.path.basename(latest)
    )
    return {"ok": True, "file": os.path.basename(latest)}


def _drop_sidecars(path):
    """删掉 WAL/-shm 残留，保证快照文件自洽。"""
    for suffix in ("-wal", "-shm", "-journal"):
        side = path + suffix
        if os.path.isfile(side):
            try:
                os.remove(side)
            except OSError:
                pass


# ── 映射导入 ────────────────────────────────────────

def import_mapping_file():
    """读映射 JSON → op_mapping upsert。返回 {'ok': True, 'imported': n, ...} 或 {'ok': False, 'error': msg}。"""
    mapping_path = _resolve_mapping_path(database.get_setting("path_mapping_file") or "")
    if not mapping_path:
        return _fail("pull", "report", database.get_setting("path_mapping_file") or "", "映射文件不可用或未配置")
    try:
        with open(mapping_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return _fail("pull", "report", mapping_path, "映射文件读取失败: %s" % e)
    if not isinstance(data, dict):
        return _fail("pull", "report", mapping_path, "映射文件格式错误（顶层应为 JSON 对象）")

    cards = data.get("cards") or []
    warnings = data.get("warnings") or []
    inserted = updated = 0
    try:
        with database.get_conn("report") as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for card in cards:
                    if not isinstance(card, dict):
                        continue  # 畸形元素跳过，不 500
                    for code in card.get("codes") or []:
                        if not isinstance(code, dict):
                            continue  # 畸形元素跳过，不 500
                        if _upsert_code(conn, card, code, warnings):
                            inserted += 1
                        else:
                            updated += 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    except sqlite3.Error as e:
        return _fail("pull", "report", mapping_path, "映射导入失败: %s" % e)

    total = inserted + updated
    sync_service.add_sync_log(
        "report", "pull", mapping_path, True,
        "映射导入 %d 行（新增 %d / 更新 %d）" % (total, inserted, updated),
    )
    return {"ok": True, "imported": total, "inserted": inserted, "updated": updated}


def _upsert_code(conn, card, code, warnings):
    """upsert 一行映射。返回 True=新增，False=更新。"""
    production_order_code = card.get("production_order_code") or ""
    working_procedure_code = code.get("code") or ""
    if not production_order_code or not working_procedure_code:
        return False
    kind = code.get("kind") or "machining"

    existing = conn.execute(
        "SELECT * FROM op_mapping WHERE production_order_code = ? AND working_procedure_code = ?",
        (production_order_code, working_procedure_code),
    ).fetchone()

    if existing and existing['source_kind']=='card':
        raise sqlite3.IntegrityError('历史映射不能覆盖正式卡任务')

    if kind in ("non_machining", "material"):
        # 非机加/物料码：kind 存原值、task 字段 NULL；不参与待确认
        verified = existing["verified"] if existing and existing["verified"] == 1 else -1
        values = {
            "kind": kind, "task_id": None, "operation_id": None, "task_no": None,
            "drawing_no": None, "part_name": None, "op_no": None, "op_name": None,
            "qty": None, "machine_no": None, "start_time": None, "end_time": None,
            "match_level": None, "warning": None, "frozen": 0, "verified": verified,
        }
    else:
        task_id = (card.get("task") or {}).get("task_id")
        operation_id = code.get("operation_id")
        if existing and existing["verified"] == 1:
            # 一次确认永久生效：任务/工序绑定不动，仅刷新快照字段
            task_id = existing["task_id"]
            operation_id = existing["operation_id"]
            verified = 1
        else:
            verified = 0 if task_id else -1
        snap = _snapshot_fields(task_id, operation_id, card, code)
        values = {
            "kind": "machining", "task_id": task_id, "operation_id": operation_id,
            "task_no": snap["task_no"], "drawing_no": snap["drawing_no"],
            "part_name": snap["part_name"], "op_no": snap["op_no"], "op_name": snap["op_name"],
            "qty": snap["qty"], "machine_no": snap["machine_no"],
            "start_time": snap["start_time"], "end_time": snap["end_time"],
            "match_level": code.get("match_level"),
            "warning": _merge_warnings(card, code, warnings),
            "frozen": snap["frozen"], "verified": verified,
        }

    conn.execute(
        """
        INSERT INTO op_mapping (production_order_code, working_procedure_code, kind, task_id,
                                operation_id, task_no, drawing_no, part_name, op_no, op_name,
                                qty, machine_no, start_time, end_time, match_level, warning,
                                frozen, verified)
        VALUES (:production_order_code, :working_procedure_code, :kind, :task_id, :operation_id,
                :task_no, :drawing_no, :part_name, :op_no, :op_name, :qty, :machine_no,
                :start_time, :end_time, :match_level, :warning, :frozen, :verified)
        ON CONFLICT(production_order_code, working_procedure_code, source_kind) DO UPDATE SET
            kind = excluded.kind,
            task_id = excluded.task_id,
            operation_id = excluded.operation_id,
            task_no = excluded.task_no,
            drawing_no = excluded.drawing_no,
            part_name = excluded.part_name,
            op_no = excluded.op_no,
            op_name = excluded.op_name,
            qty = excluded.qty,
            machine_no = excluded.machine_no,
            start_time = excluded.start_time,
            end_time = excluded.end_time,
            match_level = excluded.match_level,
            warning = excluded.warning,
            frozen = excluded.frozen,
            verified = excluded.verified
        """,
        dict(values, production_order_code=production_order_code,
             working_procedure_code=working_procedure_code),
    )
    return existing is None


def _snapshot_fields(task_id, operation_id, card, code):
    """快照字段：优先排产库副本 tasks/operations，取不到回退 JSON 码条。"""
    snap = {
        "task_no": (card.get("task") or {}).get("task_no"),
        "drawing_no": (card.get("material") or {}).get("model"),
        "part_name": (card.get("material") or {}).get("name"),
        "op_no": code.get("op_no"),
        "op_name": code.get("name"),
        "qty": code.get("qty"),
        "machine_no": code.get("machine_no"),
        "start_time": code.get("start_time"),
        "end_time": code.get("end_time"),
        "frozen": 0,
    }
    if not (task_id and operation_id) or not os.path.isfile(database.db_path("snapshot")):
        return snap
    try:
        with database.get_conn("snapshot") as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            op = conn.execute("SELECT * FROM operations WHERE id = ?", (operation_id,)).fetchone()
    except sqlite3.Error:
        return snap
    if not task or not op:
        return snap
    snap["task_no"] = task["task_no"]
    snap["drawing_no"] = task["drawing_no"]
    snap["part_name"] = task["part_name"]
    snap["op_no"] = op["op_no"] or snap["op_no"]
    snap["op_name"] = op["op_content"] or snap["op_name"]
    qty = op["quantity"]
    if qty is None:
        qty = task["quantity"]
    if qty is None:
        qty = snap["qty"]
    snap["qty"] = qty
    snap["machine_no"] = op["machine_no"] or snap["machine_no"]
    snap["start_time"] = op["start_time"] or snap["start_time"]
    snap["end_time"] = op["end_time"] or snap["end_time"]
    snap["frozen"] = 1 if task["frozen"] else 0
    return snap


def _merge_warnings(card, code, warnings):
    """合并码级 warning + warnings[] 中该码条目 + 卡级条目（卡级只合入 machining 码）。"""
    card_file = card.get("card_file")
    code_name = code.get("code")
    parts = []
    own = code.get("warning")
    if own:
        parts.append(own)
    for w in warnings:
        if not isinstance(w, dict):
            continue  # 畸形元素跳过，不 500
        if w.get("card") != card_file:
            continue
        msg = w.get("msg")
        if not msg:
            continue
        wcode = w.get("code")
        if wcode == code_name or (wcode is None and code.get("kind") == "machining"):
            if msg not in parts:
                parts.append(msg)
    return "；".join(parts) if parts else None


def _resolve_mapping_path(setting):
    """path_mapping_file 可直接指向 .json 文件，也可指向目录（优先 报工映射.json，否则最新 *.json）。"""
    if not setting:
        return None
    if os.path.isfile(setting):
        return setting
    if os.path.isdir(setting):
        direct = os.path.join(setting, "报工映射.json")
        if os.path.isfile(direct):
            return direct
        files = sorted(glob.glob(os.path.join(setting, "*.json")), key=os.path.getmtime, reverse=True)
        if files:
            return files[0]
    return None


def _fail(kind, db_key, target, msg):
    """失败：写 sync_log(ok=0) 并返回错误结构。"""
    sync_service.add_sync_log(db_key, kind, target, False, msg)
    return {"ok": False, "error": msg}
