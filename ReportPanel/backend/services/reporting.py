"""扫码 / 报工 / 检验 / 撤销核心逻辑。

- 进度口径：已交检 = SUM(有效 quantity)；已检 = SUM(合格+不合格)；上限 = op_mapping.qty 快照。
- 交检库与检验库完全独立，各自累计、各自上限。
- 错误结构统一：{"ok": False, "code": ..., "message": ...}，文案按设计 §8 / demo 原文。
"""

import json
import socket
from uuid import uuid4, UUID

import backend.auth as auth
import backend.database as database
from backend.utils import now_str

STATION = socket.gethostname()

# 仅用于提示文字；单位代码本身不变。
UNIT_LABELS = {'JJ': '机加车间', 'HGX': '修整车间', 'PQ': '喷涂车间', 'CG': '采购部', 'ZL': '质量部'}
SESSION_EXPIRED = '登录已失效，请重新登录'
# 扫码拒绝提示：按 resolve_scan 返回的 code 统一措辞，code 与判断保持不变。
SCAN_MESSAGES = {
    'INVALID': '无效二维码，请扫描流程卡上的工序二维码',
    'UNMAPPED': '系统中没有此工序的任务，请联系管理员',
    'SOURCE_REVOKED': '此流程卡已撤销，不能新增登记',
    'QUANTITY_REVIEW': '此工序数量待核实，暂不能登记，请联系管理员',
}


def _done_message(session, total):
    action = '检验' if auth.is_qc_team(session) else '登记' if session.get('mode') == 'direct' else '交检'
    return '本工序已全部%s（%d/%d）' % (action, total, total)


def unit_label(code):
    return UNIT_LABELS.get(code, code or '未知单位')


def wrong_unit_message(card_unit, session_unit):
    return '此工序属于%s，当前账号为%s，不能登记' % (unit_label(card_unit), unit_label(session_unit))


def _scan_card_unit(raw):
    """读取二维码所属单位，仅用于拒绝提示；不改变权限判断。"""
    from backend.exchange_v1 import normalize_key
    try:
        data = json.loads(raw)
        sfc, code = normalize_key(data['productionOrderCode']), normalize_key(data['workingProcedureCode'])
    except (ValueError, TypeError, KeyError):
        return None
    with database.get_db('report') as conn:
        rows = conn.execute("SELECT unit_code FROM op_mapping WHERE source_kind='card' AND active=1 "
                            "AND production_order_code=? AND working_procedure_code=?", (sfc, code)).fetchall()
    return rows[0][0] if len(rows) == 1 else None

# ── 进度 ────────────────────────────────────────────

def report_done(conn, mapping_id):
    """已交检数量（有效记录求和）。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) FROM operation_reports WHERE mapping_id = ? AND voided = 0",
        (mapping_id,),
    ).fetchone()
    return row[0]


def qc_split(conn, mapping_id):
    """已检拆分 =（合格, 不合格）全时段有效记录累计。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(qualified_qty), 0), COALESCE(SUM(rejected_qty), 0) "
        "FROM qc_reports WHERE mapping_id = ? AND voided = 0",
        (mapping_id,),
    ).fetchone()
    return row[0], row[1]


def qc_done(conn, mapping_id):
    """已检数量 = 合格 + 不合格（有效记录求和）。"""
    qualified, rejected = qc_split(conn, mapping_id)
    return qualified + rejected


def progress_of(conn, mapping, session):
    """按班组模式取进度：生产班看交检库，检验班看检验库。
    R#15：QC 会话 progress 额外带 qualified/rejected 拆分（done=两者之和）。"""
    total = mapping["qty"] or 0
    if session.get('mode') == 'direct':
        row = conn.execute('SELECT COALESCE(SUM(qualified_qty),0), COALESCE(SUM(scrap_qty),0) '
                           'FROM operation_reports WHERE mapping_id=? AND voided=0', (mapping['id'],)).fetchone()
        return dict(done=row[0]+row[1], total=total, remaining=total-row[0]-row[1],
                    qualified=row[0], rejected=row[1])
    if auth.is_qc_team(session):
        qualified, rejected = qc_split(conn, mapping["id"])
        return {
            "done": qualified + rejected, "total": total,
            "remaining": total - qualified - rejected,
            "qualified": qualified, "rejected": rejected,
        }
    done = report_done(conn, mapping["id"])
    return {"done": done, "total": total, "remaining": total - done}


# ── 扫码 ────────────────────────────────────────────

def do_scan(session_id, raw):
    """扫码解析（设计 §6.2/6.3 流程 1-3 步）。"""
    session = auth.get_session(session_id)
    if not session:
        return {"ok": False, "code": "SESSION_INVALID", "message": SESSION_EXPIRED}

    if not session.get('legacy'):
        from backend.services.task_catalog import resolve_scan
        try:
            resolved = resolve_scan(raw,session_id)
        except auth.AccessDenied:
            card_unit = _scan_card_unit(raw)
            if card_unit and card_unit != session.get('unit_code'):
                raise auth.AccessDenied(wrong_unit_message(card_unit, session.get('unit_code')))
            raise
        if not resolved['ok']:
            if resolved.get('code') in SCAN_MESSAGES:
                resolved = dict(resolved, message=SCAN_MESSAGES[resolved['code']])
            return resolved
        mapping = resolved['mapping']
        db_key = 'qc' if auth.is_qc_team(session) else 'report'
        with database.get_db(db_key) as conn:
            progress = progress_of(conn,mapping,session)
        if progress['remaining'] <= 0:
            return dict(ok=False,code='DONE',message=_done_message(session, progress['total']))
        from backend.services.first_article import read_status
        return dict(ok=True,result='ok',mapping_id=mapping['id'],card=dict(
            production_order_code=mapping['production_order_code'],working_procedure_code=mapping['working_procedure_code'],
            card_op_id=mapping['card_op_id'],unit_code=mapping['unit_code'],kind='card',
            material_code=mapping['material_code'],
            task_no=mapping['task_no'],drawing_no=mapping['drawing_no'],part_name=mapping['part_name'],
            op_no=mapping['op_no'],op_name=mapping['op_name'],qty=mapping['qty'],
            machine_no=None,start_time=None,end_time=None,frozen=0,progress=progress,
            first_article=read_status(mapping['card_op_id'], mapping['unit_code'])))

    raw = (raw or "").strip()
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"ok": False, "code": "INVALID", "message": SCAN_MESSAGES['INVALID']}
    if not isinstance(parsed, dict):
        return {"ok": False, "code": "INVALID", "message": SCAN_MESSAGES['INVALID']}
    production_order_code = (parsed.get("productionOrderCode") or "").strip()
    working_procedure_code = (parsed.get("workingProcedureCode") or "").strip()
    if not production_order_code or not working_procedure_code:
        return {"ok": False, "code": "INVALID", "message": SCAN_MESSAGES['INVALID']}

    with database.get_db("report") as conn:
        mapping = conn.execute(
            "SELECT * FROM op_mapping WHERE production_order_code = ? AND working_procedure_code = ?",
            (production_order_code, working_procedure_code),
        ).fetchone()

    if mapping is None:
        return {
            "ok": False, "code": "UNMAPPED", "message": SCAN_MESSAGES['UNMAPPED'],
            "detail": {"raw": raw},
        }
    if mapping["kind"] == "material":
        return {"ok": True, "result": "material"}
    if mapping["kind"] == "non_machining":
        message = "非机加工序，无需检验" if auth.is_qc_team(session) else "非机加工序，无需交检"
        return {"ok": False, "code": "NON_MACHINING", "message": message}
    _mapping_access(session_id, mapping)
    if mapping["source_kind"] != "card" and mapping["verified"] != 1:
        return {
            "ok": False, "code": "UNMAPPED", "message": SCAN_MESSAGES['UNMAPPED'],
            "detail": {"raw": raw},
        }

    db_key = "qc" if auth.is_qc_team(session) else "report"
    with database.get_db(db_key) as conn:
        progress = progress_of(conn, mapping, session)

    if progress["remaining"] <= 0:
        return {"ok": False, "code": "DONE", "message": _done_message(session, progress["total"])}

    from backend.services.first_article import read_status
    return {
        "ok": True,
        "result": "ok",
        "mapping_id": mapping["id"],
        "card": {
            "production_order_code": mapping["production_order_code"],
            "working_procedure_code": mapping["working_procedure_code"],
            "kind": mapping["kind"],
            "task_no": mapping["task_no"],
            "drawing_no": mapping["drawing_no"],
            "part_name": mapping["part_name"],
            "op_no": mapping["op_no"],
            "op_name": mapping["op_name"],
            "qty": mapping["qty"],
            "machine_no": mapping["machine_no"],
            "start_time": mapping["start_time"],
            "end_time": mapping["end_time"],
            "frozen": 1 if mapping["frozen"] else 0,
            "progress": progress,
            "first_article": read_status(mapping['card_op_id'], mapping['unit_code']),
        },
    }


# ── 交检报工 ────────────────────────────────────────

def _mapping_access(session_id, mapping, session=None):
    session = session if session is not None else auth.get_session(session_id)
    if not session: raise auth.AccessDenied(SESSION_EXPIRED)
    if mapping['source_kind']=='card':
        if session['unit_code'] != mapping['unit_code']:
            raise auth.AccessDenied(wrong_unit_message(mapping['unit_code'], session['unit_code']))
        if mapping['qty'] is None or not mapping['active']:
            raise auth.AccessDenied('此工序数量或状态待核实，暂不能登记，请联系管理员')
        from backend.services.task_catalog import source_lifecycle
        if source_lifecycle(mapping)=='revoked':
            raise auth.AccessDenied(SCAN_MESSAGES['SOURCE_REVOKED'])
    elif not session.get('legacy'):
        raise auth.AccessDenied('旧联调数据不能登记，请扫描正式流程卡')


def _load_mapping(mapping_id):
    with database.get_db("report") as conn:
        return conn.execute("SELECT * FROM op_mapping WHERE id = ?", (mapping_id,)).fetchone()


def _is_whole_number(value):
    """JSON 数字：int 直接通过；float 且为整数值也通过（3.0 → 3）。bool 不通过。"""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and value.is_integer()


def do_report(session_id, mapping_id, quantity, mode="production"):
    """交检报工：BEGIN IMMEDIATE 事务内「重读剩余 + 校验 0<数量≤剩余 + 插入 + 提交」。"""
    session = auth.get_session(session_id)
    if not session:
        return {"ok": False, "code": "SESSION_INVALID", "message": SESSION_EXPIRED}
    if session.get("mode") != mode:
        # R#11：服务端强制模式路由——检验班必须走 /api/qc（路由层转 HTTP 403）
        return {"ok": False, "code": "WRONG_TEAM_MODE", "message": "检验账号请使用检验登记"}

    if not _is_whole_number(quantity):
        return _qty_invalid(mapping_id)
    quantity = int(quantity)
    if quantity < 1:
        return _qty_invalid(mapping_id)

    mapping = _load_mapping(mapping_id)
    if mapping is None:
        return {"ok": False, "code": "NOT_FOUND", "message": "工序不存在，请重新扫码"}
    _mapping_access(session_id, mapping)
    if mapping["source_kind"] != "card" and mapping["verified"] != 1:
        return {"ok": False, "code": "UNMAPPED", "message": SCAN_MESSAGES['UNMAPPED']}

    with database.get_conn("report") as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            done = report_done(conn, mapping_id)
            total = mapping["qty"] or 0
            remaining = total - done
            if quantity > remaining:
                conn.rollback()
                if remaining <= 0:
                    # R#14：快照数量缩减导致剩余≤0 → DONE 文案，绝不显示负剩余
                    return {"ok": False, "code": "DONE",
                            "message": "本工序已全部交检（%d/%d）" % (total, total)}
                return {"ok": False, "code": "REMAINING_CHANGED",
                        "message": "剩余数量已变化，现剩 %d 件，请重新填写" % remaining}
            snap = snapshot_fields(mapping)
            cur = conn.execute(
                "INSERT INTO operation_reports (mapping_id, task_id, op_no, team, quantity, "
                "reported_at, station, session_id, voided, task_no, drawing_no, part_name, op_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (mapping_id, snap["task_id"], snap["op_no"], session["team"], quantity,
                 now_str(), STATION, session_id, snap["task_no"], snap["drawing_no"],
                 snap["part_name"], snap["op_name"]),
            )
            record_id = cur.lastrowid
            _save_record_identity(conn,'operation_reports',record_id,session,mapping)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    from backend.services import backup

    backup.enqueue_backup("report")
    return {"ok": True, "record_id": record_id,
            "badge": _badge(False, done + quantity, total)}


def _qty_invalid(mapping_id):
    """数量非整数或 <1（文案需要剩余数：非权威预读一次）。"""
    remaining = 0
    mapping = _load_mapping(mapping_id)
    if mapping is not None:
        with database.get_db("report") as conn:
            done = report_done(conn, mapping_id)
        remaining = max(0, (mapping["qty"] or 0) - done)
    return {"ok": False, "code": "QTY_INVALID",
            "message": "数量应为 1～%d 的整数" % remaining}


# ── 检验报工 ────────────────────────────────────────

def do_qc(session_id, mapping_id, qualified_qty, rejected_qty):
    """检验报工：合计≥1 且 累计(合格+不合格)≤工序数量，BEGIN IMMEDIATE 事务内重读。"""
    session = auth.get_session(session_id)
    if not session:
        return {"ok": False, "code": "SESSION_INVALID", "message": SESSION_EXPIRED}
    if session.get("mode") != "quality":
        # R#11：服务端强制模式路由——生产班组必须走 /api/report（路由层转 HTTP 403）
        return {"ok": False, "code": "WRONG_TEAM_MODE", "message": "生产账号请使用交检登记"}

    if not _is_whole_number(qualified_qty) or not _is_whole_number(rejected_qty):
        return _qc_qty_invalid(mapping_id)
    qualified_qty = int(qualified_qty)
    rejected_qty = int(rejected_qty)
    if qualified_qty < 0 or rejected_qty < 0:
        return _qc_qty_invalid(mapping_id)
    if qualified_qty + rejected_qty < 1:
        return {"ok": False, "code": "QC_TOTAL_ZERO", "message": "合格数与报废数合计至少为 1"}

    mapping = _load_mapping(mapping_id)
    if mapping is None:
        return {"ok": False, "code": "NOT_FOUND", "message": "工序不存在，请重新扫码"}
    _mapping_access(session_id, mapping)
    if mapping["source_kind"] != "card" and mapping["verified"] != 1:
        return {"ok": False, "code": "UNMAPPED", "message": SCAN_MESSAGES['UNMAPPED']}

    with database.get_conn("qc") as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            done = qc_done(conn, mapping_id)
            total = mapping["qty"] or 0
            remaining = total - done
            if qualified_qty + rejected_qty > remaining:
                conn.rollback()
                if remaining <= 0:
                    # R#14：快照数量缩减导致剩余可检≤0 → DONE 文案，绝不显示负剩余
                    return {"ok": False, "code": "DONE",
                            "message": "本工序已全部检验（%d/%d）" % (total, total)}
                return {"ok": False, "code": "REMAINING_CHANGED",
                        "message": "已检数量已变化，现可检 %d 件，请重新填写" % remaining}
            snap = snapshot_fields(mapping)
            cur = conn.execute(
                "INSERT INTO qc_reports (mapping_id, task_id, op_no, team, qualified_qty, "
                "rejected_qty, reported_at, station, session_id, voided, task_no, drawing_no, "
                "part_name, op_name) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (mapping_id, snap["task_id"], snap["op_no"], session["team"], qualified_qty,
                 rejected_qty, now_str(), STATION, session_id, snap["task_no"], snap["drawing_no"],
                 snap["part_name"], snap["op_name"]),
            )
            record_id = cur.lastrowid
            _save_record_identity(conn,'qc_reports',record_id,session,mapping)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    from backend.services import backup

    backup.enqueue_backup("qc")
    return {"ok": True, "record_id": record_id,
            "badge": _badge(True, done + qualified_qty + rejected_qty, total)}


def _qc_qty_invalid(mapping_id):
    remaining = 0
    mapping = _load_mapping(mapping_id)
    if mapping is not None:
        with database.get_db("qc") as conn:
            done = qc_done(conn, mapping_id)
        remaining = max(0, (mapping["qty"] or 0) - done)
    return {"ok": False, "code": "QTY_INVALID",
            "message": "数量应为 0～%d 的整数" % remaining}


# ── 撤销（当班） ────────────────────────────────────

VOID_TABLES = {"report": ("report", "operation_reports"), "qc": ("qc", "qc_reports")}


def do_void(session_id, kind, record_id):
    """当班撤销：记录未 voided 且 record.team == session.team 且 reported_at >= login_at。
    一律 voided=1 更新，绝不 DELETE。"""
    session = auth.get_session(session_id)
    if not session:
        return {"ok": False, "code": "SESSION_INVALID", "message": SESSION_EXPIRED}
    if not session.get('legacy'):
        return dict(ok=False, code='CORRECTION_REQUIRED', message='请在登记清单中点击“作废”并填写原因')
    if kind not in VOID_TABLES:
        return {"ok": False, "code": "INVALID_KIND", "message": "无效的记录类型"}
    db_key, table = VOID_TABLES[kind]

    with database.get_conn(db_key) as conn:
        row = conn.execute(
            "SELECT * FROM %s WHERE id = ?" % table, (record_id,)
        ).fetchone()
        if row is None:
            return {"ok": False, "code": "NOT_FOUND", "message": "记录不存在"}
        mapping = _load_mapping(row['mapping_id'])
        if mapping is None: return dict(ok=False,code='NOT_FOUND',message='工序不存在')
        _mapping_access(session_id,mapping)
        auth.require_access(session_id,mapping['unit_code'] if mapping['source_kind']=='card' else 'JJ',
                            'quality' if kind=='qc' else ('direct' if session['mode']=='direct' else 'production'), action='scan')
        if row["voided"]:
            return {"ok": False, "code": "ALREADY_VOIDED", "message": "该记录已撤销"}
        if row["team"] != session["team"] or row["reported_at"] < session["login_at"]:
            return {"ok": False, "code": "VOID_FORBIDDEN",
                    "message": "非本班记录，请联系管理员处理"}
        conn.execute("UPDATE %s SET voided = 1 WHERE id = ?" % table, (record_id,))
        conn.commit()

    from backend.services import backup

    backup.enqueue_backup(kind)
    return {"ok": True, "voided": record_id}


# ── 今日清单 ────────────────────────────────────────

def do_list(session_id):
    """本班组今日记录 + 合计。检验班返回检验记录（合格/不合格），生产班返回交检记录。"""
    session = auth.get_session(session_id)
    if not session:
        return {"ok": False, "code": "SESSION_INVALID", "message": SESSION_EXPIRED}
    if not session.get('legacy'):
        from backend.services.corrections import history
        result = history(session_id, today=True)
        from backend.services.first_article import read_statuses
        statuses = read_statuses((r['card_op_id'], r['unit_code']) for r in result.get('records', []))
        for row in result.get('records', []):
            row['first_article'] = statuses[(row['card_op_id'], row['unit_code'])]
            row['first_article_state'] = statuses[(row['card_op_id'], row['unit_code'])]['state']
        return result

    is_qc = auth.is_qc_team(session)
    db_key = "qc" if is_qc else "report"
    table = "qc_reports" if is_qc else "operation_reports"

    with database.get_db(db_key) as conn:
        rows = conn.execute(
            "SELECT * FROM %s WHERE team = ? AND date(reported_at) = date('now', 'localtime') "
            "ORDER BY id DESC" % table,
            (session["team"],),
        ).fetchall()

    records = []
    card_units = {}
    totals = {"qualified_qty": 0, "rejected_qty": 0} if is_qc else {"quantity": 0}
    for row in rows:
        mapping = _load_mapping(row['mapping_id'])
        if not session.get('legacy') and (mapping is None or mapping['source_kind']!='card' or mapping['unit_code']!=session['unit_code']):
            continue
        card_units[row['mapping_id']] = (mapping['card_op_id'], mapping['unit_code']) if mapping else (None, None)
        # R#16：can_void 与 /api/void 当班规则完全一致（未撤销 + 本班组 + login_at 之后）
        can_void = (
            not row["voided"]
            and row["team"] == session["team"]
            and row["reported_at"] >= session["login_at"]
        )
        if is_qc:
            records.append({
                "id": row["id"], "mapping_id": row["mapping_id"], "task_id": row["task_id"],
                "task_no": row["task_no"], "drawing_no": row["drawing_no"],
                "part_name": row["part_name"], "op_no": row["op_no"], "op_name": row["op_name"],
                "qualified_qty": row["qualified_qty"], "rejected_qty": row["rejected_qty"],
                "reported_at": row["reported_at"], "voided": 1 if row["voided"] else 0,
                "can_void": can_void,
            })
            if not row["voided"]:
                totals["qualified_qty"] += row["qualified_qty"]
                totals["rejected_qty"] += row["rejected_qty"]
        else:
            records.append({
                "id": row["id"], "mapping_id": row["mapping_id"], "task_id": row["task_id"],
                "task_no": row["task_no"], "drawing_no": row["drawing_no"],
                "part_name": row["part_name"], "op_no": row["op_no"], "op_name": row["op_name"],
                "quantity": row["quantity"],
                "reported_at": row["reported_at"], "voided": 1 if row["voided"] else 0,
                "can_void": can_void,
            })
            if not row["voided"]:
                totals["quantity"] += row["quantity"]

    from backend.services.first_article import read_statuses
    statuses = read_statuses(card_units.values())
    for record in records:
        record['first_article'] = statuses[card_units[record['mapping_id']]]
        record['first_article_state'] = statuses[card_units[record['mapping_id']]]['state']
    return {"ok": True, "records": records, "totals": totals}


def _badge(is_qc, done, total):
    """成功徽章文案（demo 原文）。"""
    if is_qc:
        if done >= total:
            return {"state": "full", "text": "已检 %d/%d · 本工序检验完成" % (done, total)}
        return {"state": "half", "text": "已检 %d/%d · 还可检 %d 件" % (done, total, total - done)}
    if done >= total:
        return {"state": "full", "text": "已交检 %d/%d · 本工序交检完成" % (done, total)}
    return {"state": "half", "text": "已交检 %d/%d · 剩余 %d 件" % (done, total, total - done)}


def snapshot_fields(mapping):
    """报工/检验记录冗余的显示快照字段。"""
    return {
        "task_id": mapping["task_id"],
        "op_no": mapping["op_no"],
        "task_no": mapping["task_no"],
        "drawing_no": mapping["drawing_no"],
        "part_name": mapping["part_name"],
        "op_name": mapping["op_name"],
    }


def _save_record_identity(conn,table,record_id,session,mapping):
    conn.execute('UPDATE '+table+' SET account_id=?,card_op_id=?,unit_code=?,mode=?,team_id=? WHERE id=?',
        (session.get('account_id'),mapping['card_op_id'],session.get('unit_code'),session.get('mode'),session['team_id'],record_id))


def normalize_values(unit, mode, values):
    """Strict channel whitelist. Integer-only business quantities, never truncate."""
    keys = ('production_qty',) if mode == 'production' or unit == 'CG' else ('qualified_qty', 'scrap_qty')
    if not isinstance(values, dict) or set(values) != set(keys):
        raise ValueError('登记内容与当前登记类别不符，请刷新页面')
    if any(not _is_whole_number(v) or v < 0 or v > 2147483647 for v in values.values()):
        raise ValueError('数量应为整数，本次至少登记 1 件')
    normalized = {k: int(values[k]) for k in keys}
    if sum(normalized.values()) < 1:
        raise ValueError('本次至少登记 1 件')
    if unit == 'CG':
        return dict(production_qty=normalized['production_qty'], qualified_qty=normalized['production_qty'], scrap_qty=0)
    return dict(production_qty=normalized.get('production_qty', 0),
                qualified_qty=normalized.get('qualified_qty', 0), scrap_qty=normalized.get('scrap_qty', 0))


def effective_totals(conn, mapping, mode):
    if mode == 'quality':
        good, scrap = qc_split(conn, mapping['id'])
        production = 0
    elif mode == 'direct':
        row = conn.execute('SELECT COALESCE(SUM(quantity),0),COALESCE(SUM(qualified_qty),0),'
                           'COALESCE(SUM(scrap_qty),0) FROM operation_reports WHERE mapping_id=? AND voided=0',
                           (mapping['id'],)).fetchone()
        production, good, scrap = row
    else:
        production, good, scrap = report_done(conn, mapping['id']), 0, 0
    return dict(production_qty=production, qualified_qty=good, scrap_qty=scrap,
                card_qty=mapping['qty'], qualified_complete=good == mapping['qty'])


def result_of(conn, table, rid, mapping, mode):
    row = conn.execute('SELECT * FROM '+table+' WHERE id=?', (rid,)).fetchone()
    totals = effective_totals(conn, mapping, mode)
    if mode == 'production':
        badge = _badge(False, totals['production_qty'], mapping['qty'])
    else:
        badge = dict(state='full' if totals['qualified_complete'] else 'half',
                     text='合格 %d/%d · 报废 %d' % (totals['qualified_qty'], mapping['qty'], totals['scrap_qty']))
    return dict(ok=True, record_id=('qc:' if mode == 'quality' else 'report:')+row['record_uid'],
                local_id=rid, revision=row['revision'], effective_totals=totals, badge=badge,
                saved=True, publish_state='pending')


def _quantity_response(result, mapping):
    """Enrich a response after its transaction; never mutate the durable receipt."""
    if not result.get('ok'):
        return result
    from backend.services.first_article import FIRST_ARTICLE_UNITS, read_status
    response = dict(result)
    try:
        response['first_article'] = read_status(mapping['card_op_id'], mapping['unit_code'])
    except Exception:
        response['first_article'] = dict(required=mapping['unit_code'] in FIRST_ARTICLE_UNITS, state='unknown')
    return response


@database.business_serialized
def submit_report(session_id, request_id, card_op_id, values, identity=None):
    session = auth.get_session(session_id)
    if not session:
        return dict(ok=False, code='SESSION_INVALID', message=SESSION_EXPIRED)
    if not valid_request_id(request_id):
        return dict(ok=False, code='REQUEST_INVALID', message='提交数据异常，请刷新页面后重试')
    if identity is not None:auth.verify_request_intent(session,identity)
    if not isinstance(card_op_id, str) or len(card_op_id) != 64 or any(c not in '0123456789abcdef' for c in card_op_id):
        return dict(ok=False, code='NOT_FOUND', message='工序信息无效，请重新扫码')
    with database.get_db('report') as conn:
        mapping = conn.execute('SELECT * FROM op_mapping WHERE card_op_id=? AND source_kind=\'card\'',
                               (card_op_id,)).fetchone()
    if mapping is None:
        return dict(ok=False, code='NOT_FOUND', message=SCAN_MESSAGES['UNMAPPED'])
    mode = session['mode']
    # Authenticate the original channel before receipts; source state cannot erase a saved UUID.
    auth._require_snapshot_access(session,mapping['unit_code'],mode,session['team_id'])
    try:
        numbers = normalize_values(mapping['unit_code'], mode, values)
    except ValueError as exc:
        return dict(ok=False, code='QTY_INVALID', message=str(exc))
    key, table = ('qc', 'qc_reports') if mode == 'quality' else ('report', 'operation_reports')
    payload = canonical_json(dict(action='submit', account_id=session['account_id'], unit_code=mapping['unit_code'],
                                 mode=mode, team_id=session['team_id'], card_op_id=card_op_id, values=numbers))
    with database.get_conn(key) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if receipt_in_other_channel(key, request_id):
                return dict(ok=False,code='REQUEST_CONFLICT',message='上一笔提交信息不一致，请联系管理员核查')
            replay = replay_request(conn, request_id, payload)
            if replay is not None:
                conn.rollback()
            else:
                from backend.services.restore import reconciliation_guard
                blocked=reconciliation_guard(request_id)
                if blocked:return blocked
                from backend.services.task_catalog import source_lifecycle
                try:
                    if source_lifecycle(mapping)=='revoked':
                        return dict(ok=False,code='SOURCE_REVOKED',error_code='source_revoked',message=SCAN_MESSAGES['SOURCE_REVOKED'],details=dict(card_op_id=card_op_id,unit_code=mapping['unit_code']))
                except (ValueError, TypeError, KeyError) as exc:
                    return dict(ok=False,code='CARD_INVALID',message=str(exc))
                _mapping_access(session_id,mapping,session)
                totals = effective_totals(conn, mapping, mode)
                done = totals['production_qty'] if mode == 'production' else totals['qualified_qty']+totals['scrap_qty']
                added = numbers['production_qty'] if mode == 'production' else numbers['qualified_qty']+numbers['scrap_qty']
                if done+added > mapping['qty']:
                    conn.rollback()
                    return dict(ok=False, code='REMAINING_CHANGED', message='超过剩余数量，现剩 %d 件，请重新填写' % max(0,mapping['qty']-done))
                fields = dict(mapping_id=mapping['id'], **snapshot_fields(mapping), team=session['team'],
                    reported_at=now_str(), station=STATION, session_id=session_id, voided=0,
                    record_uid=str(uuid4()), revision=1)
                if mode == 'quality':
                    fields.update(qualified_qty=numbers['qualified_qty'], rejected_qty=numbers['scrap_qty'])
                else:
                    fields.update(quantity=numbers['production_qty'] if mode == 'production' or mapping['unit_code']=='CG' else added,
                                  qualified_qty=numbers['qualified_qty'], scrap_qty=numbers['scrap_qty'])
                names = list(fields)
                rid = conn.execute('INSERT INTO '+table+' ('+','.join(names)+') VALUES ('+','.join('?' for _ in names)+')',
                                   [fields[n] for n in names]).lastrowid
                _save_record_identity(conn, table, rid, session, mapping)
                result = result_of(conn, table, rid, mapping, mode)
                database.mark_publication(conn, mapping['unit_code'])
                save_receipt(conn, request_id, payload, result)
                conn.commit()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, database.sqlite3.Error):
                exc.code = 'persistence_failed'
            raise
        finally:
            if conn.in_transaction: conn.rollback()
    if replay is not None:
        return _quantity_response(replay, mapping)
    from backend.services import backup
    from backend.services.publication import request_publication
    request_publication(mapping['unit_code'])
    return _quantity_response(result, mapping)


def valid_request_id(value):
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def replay_request(conn, request_id, payload):
    row = conn.execute('SELECT * FROM request_receipts WHERE request_id=?', (request_id,)).fetchone()
    if row is None:
        return None
    if row['payload_json'] != payload:
        return dict(ok=False, code='REQUEST_CONFLICT', message='上一笔提交内容已变化，为防止重复登记已拒绝，请联系管理员核查')
    return json.loads(row['result_json'])


def save_receipt(conn, request_id, payload, result):
    conn.execute('INSERT INTO request_receipts VALUES (?,?,?)', (request_id, payload, canonical_json(result)))


def receipt_in_other_channel(key, request_id):
    with database.get_db('qc' if key == 'report' else 'report') as other:
        return other.execute('SELECT 1 FROM request_receipts WHERE request_id=?', (request_id,)).fetchone() is not None


@database.business_serialized
def request_status(session_id, request_id, identity, original_session_id=None):
    session = auth.get_session(session_id)
    if not session:
        return dict(ok=False,code='SESSION_INVALID',message='登录已失效，请重新登录后再核对上一笔')
    if not valid_request_id(request_id) or not isinstance(identity,dict):
        return dict(ok=False,code='REQUEST_INVALID',message='上一笔提交信息不完整，请联系管理员核查')
    fields = ('account_id','username','unit_code','mode','team_id')
    if any(identity.get(k) != session.get(k) for k in fields):
        raise auth.AccessDenied('请用提交上一笔时的账号和班组登录后核对')
    retired = False
    proof = None
    if isinstance(original_session_id,str) and original_session_id and original_session_id != session_id:
        proof = auth.session_issuance_proof(original_session_id)
        if proof and (any(proof.get(k) != session.get(k) for k in ('account_id','username')) or
                not any(all(scope.get(k) == session.get(k) for k in ('unit_code','mode','team_id'))
                        for scope in proof['scopes'])):
            raise auth.AccessDenied('账号或班组与上一笔不一致，请联系管理员核查')
        original = auth.get_session(original_session_id)
        if original and any(original.get(k) != session.get(k) for k in ('account_id','username')):
            raise auth.AccessDenied('账号与上一笔不一致，请联系管理员核查')
        # BUSINESS_LOCK orders this lookup against an in-flight original write:
        # that write either committed first or can no longer authorize afterwards.
        auth.logout(original_session_id)
        retired = True
    for key in ('report','qc'):
        with database.get_db(key) as conn:
            row = conn.execute('SELECT * FROM request_receipts WHERE request_id=?', (request_id,)).fetchone()
        if row:
            payload = json.loads(row['payload_json'])
            if any(payload.get(k) != session.get(k) for k in ('account_id','unit_code','mode','team_id')):
                raise auth.AccessDenied('账号或班组与上一笔不一致，请联系管理员核查')
            return dict(ok=True,state='saved',result=json.loads(row['result_json']))
    from backend.services.restore import reconciliation_status
    recovery=reconciliation_status()
    if request_id in recovery.get('resolved_requests',{}):
        return dict(ok=True,state='reconciled',message='上一笔已由管理员处理，请按管理员说明继续')
    if request_id in recovery.get('missing_request_ids',[]) or (recovery.get('restored_at') and not proof):
        return dict(ok=True,state='unknown',message='数据恢复后无法确认上一笔是否已保存，请联系管理员核对')
    if retired:
        return dict(ok=True,state='not_saved',message='上一笔未保存，请核对后重新登记')
    return dict(ok=True,state='unknown',message='无法确认上一笔是否已保存，请联系管理员核查')


def submit_compat(session_id, request_id, mapping_id, values, mode):
    """Formal mapping-id routes use the same authority; historical test routes stay legacy."""
    session = auth.get_session(session_id)
    if session and not session.get('legacy'):
        if type(mapping_id) is not int or mapping_id < 1:
            return dict(ok=False, code='NOT_FOUND', message='工序信息无效，请重新扫码')
        mapping = _load_mapping(mapping_id)
        if mapping is None:
            return dict(ok=False, code='NOT_FOUND', message='工序不存在，请重新扫码')
        return submit_report(session_id, request_id, mapping['card_op_id'], values)
    if mode == 'quality':
        return do_qc(session_id, mapping_id, values.get('qualified_qty'), values.get('scrap_qty'))
    return do_report(session_id, mapping_id, values.get('production_qty'), mode)
