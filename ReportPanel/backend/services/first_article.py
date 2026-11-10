"""Local first article decisions; never affect quantities or coverage. Published only via first_article_v1 when approved."""
from contextlib import closing
from uuid import uuid4

from backend import auth, database
from backend.services import reporting
from backend.utils import now_str

FIRST_ARTICLE_UNITS = ('JJ',)


def _empty(unit_code):
    return dict(required=unit_code in FIRST_ARTICLE_UNITS, state='none',
                checked_at=None, username=None, note='', record_uid=None, team_id=None)


def status_many(conn_qc, card_op_ids, unit_code):
    """Batch by card identity; an active pass wins, otherwise latest active fail."""
    ids = list(dict.fromkeys(card_op_ids))
    statuses = {oid: _empty(unit_code) for oid in ids}
    if unit_code not in FIRST_ARTICLE_UNITS:
        return statuses
    for start in range(0, len(ids), 400):
        batch = ids[start:start+400]
        rows = conn_qc.execute(
            'SELECT card_op_id,result,checked_at,username,note,record_uid,team_id FROM first_article_checks '
            'WHERE unit_code=? AND voided=0 AND card_op_id IN ('+','.join('?' for _ in batch)+') '
            "ORDER BY CASE result WHEN 'pass' THEN 0 ELSE 1 END,checked_at DESC,id DESC",
            [unit_code]+batch)
        for row in rows:
            current = statuses[row['card_op_id']]
            if current['state'] == 'none':
                current.update(state='passed' if row['result'] == 'pass' else 'failed',
                               checked_at=row['checked_at'], username=row['username'], note=row['note'],
                               record_uid=row['record_uid'], team_id=row['team_id'])
    return statuses


def status(conn_qc, card_op_id, unit_code):
    return status_many(conn_qc, [card_op_id], unit_code)[card_op_id]


def read_statuses(card_units):
    """Optional display enrichment: one read-only QC connection, bounded batch queries."""
    pairs = list(dict.fromkeys(card_units))
    result = {pair: _empty(pair[1]) for pair in pairs}
    needed = [pair for pair in pairs if pair[1] in FIRST_ARTICLE_UNITS]
    if not needed:
        return result
    from backend.services.publication import readonly
    try:
        with closing(readonly(database.QC_DB_PATH)) as conn:
            for unit in FIRST_ARTICLE_UNITS:
                ids = [oid for oid, code in needed if code == unit]
                for oid, value in status_many(conn, ids, unit).items():
                    result[(oid, unit)] = value
    except (database.sqlite3.Error, OSError):
        for pair in needed:
            result[pair] = dict(required=True, state='unknown')
    return result


def read_status(card_op_id, unit_code):
    return read_statuses([(card_op_id, unit_code)])[(card_op_id, unit_code)]


def _failure(code, message):
    return dict(ok=False, code=code, message=message)


def _mapping(card_op_id):
    if (not isinstance(card_op_id, str) or len(card_op_id) != 64
            or any(c not in '0123456789abcdef' for c in card_op_id)):
        return None
    with database.get_db('report') as conn:
        return conn.execute("SELECT * FROM op_mapping WHERE card_op_id=? AND source_kind='card'",
                            (card_op_id,)).fetchone()


def _require_enabled(unit_code):
    if unit_code not in FIRST_ARTICLE_UNITS:
        raise auth.AccessDenied('该单位暂未启用首件检验')


@database.business_serialized
def get_status(session_id, card_op_id):
    session = auth.get_session(session_id)
    if not session:
        return _failure('SESSION_INVALID', reporting.SESSION_EXPIRED)
    if session.get('role') != 'admin':
        _require_enabled(session.get('unit_code'))
    mapping = _mapping(card_op_id)
    if mapping is None:
        return _failure('NOT_FOUND', reporting.SCAN_MESSAGES['UNMAPPED'])
    if session.get('role') == 'admin':
        _require_enabled(mapping['unit_code'])
    auth._require_snapshot_access(session, mapping['unit_code'],
                                  action='admin' if session.get('role') == 'admin' else 'scan')
    return dict(ok=True, first_article=read_status(card_op_id, mapping['unit_code']))


@database.business_serialized
def record(session_id, request_id, card_op_id, result, note, identity):
    session = auth.get_session(session_id)
    if not session:
        return _failure('SESSION_INVALID', reporting.SESSION_EXPIRED)
    if not reporting.valid_request_id(request_id):
        return _failure('REQUEST_INVALID', '提交数据异常，请刷新页面后重试')
    auth.verify_request_intent(session, identity)
    if session.get('legacy'):
        raise auth.AccessDenied('首件检验需要明确账号权限')
    _require_enabled(session.get('unit_code'))
    auth._require_snapshot_access(session, mode='quality')
    mapping = _mapping(card_op_id)
    if mapping is None:
        return _failure('NOT_FOUND', reporting.SCAN_MESSAGES['UNMAPPED'])
    auth._require_snapshot_access(session, mapping['unit_code'], 'quality', session['team_id'])
    if result not in ('pass', 'fail'):
        return _failure('RESULT_INVALID', '首件结果应为合格或不合格')
    if not isinstance(note, str) or len(note) > 200:
        return _failure('NOTE_INVALID', '首件备注最多200字')
    if result == 'fail' and not note.strip():
        return _failure('NOTE_REQUIRED', '首件不合格必须填写原因')
    payload = reporting.canonical_json(dict(action='first_article', account_id=session['account_id'],
        unit_code=session['unit_code'], mode=session['mode'], team_id=session['team_id'],
        card_op_id=card_op_id, result=result, note=note.strip()))
    with database.get_conn('qc') as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if reporting.receipt_in_other_channel('qc', request_id):
                return _failure('REQUEST_CONFLICT', '上一笔提交信息不一致，请联系管理员核查')
            replay = reporting.replay_request(conn, request_id, payload)
            if replay is not None:
                return replay
            from backend.services.restore import reconciliation_guard
            blocked = reconciliation_guard(request_id)
            if blocked:
                return blocked
            from backend.services.task_catalog import source_lifecycle
            try:
                if source_lifecycle(mapping) == 'revoked':
                    return dict(ok=False, code='SOURCE_REVOKED', error_code='source_revoked',
                        message=reporting.SCAN_MESSAGES['SOURCE_REVOKED'],
                        details=dict(card_op_id=card_op_id, unit_code=mapping['unit_code']))
            except (ValueError, TypeError, KeyError) as exc:
                return _failure('CARD_INVALID', str(exc))
            reporting._mapping_access(session_id, mapping, session)
            if status(conn, card_op_id, mapping['unit_code'])['state'] == 'passed':
                return _failure('ALREADY_PASSED', '该工序首件已合格')
            uid = str(uuid4())
            conn.execute('INSERT INTO first_article_checks '
                '(record_uid,card_op_id,unit_code,result,note,account_id,username,team_id,checked_at) '
                'VALUES (?,?,?,?,?,?,?,?,?)', (uid, card_op_id, mapping['unit_code'], result,
                note.strip(), session['account_id'], session['username'], session['team_id'], now_str()))
            from backend.services import first_article_exchange
            debt = bool(first_article_exchange.extensions(mapping['unit_code']))
            if debt:
                database.mark_publication(conn, mapping['unit_code'])
            response = dict(ok=True, saved=True, record_uid=uid, record_id='first_article:'+uid,
                            revision=1, first_article=status(conn, card_op_id, mapping['unit_code']))
            reporting.save_receipt(conn, request_id, payload, response)
            conn.commit()
            if debt:
                from backend.services.publication import request_publication
                request_publication(mapping['unit_code'])
            return response
        except database.sqlite3.Error as exc:
            exc.code = 'persistence_failed'
            raise
        finally:
            if conn.in_transaction:
                conn.rollback()


def _authorize_void(session, row):
    _require_enabled(row['unit_code'])
    if session.get('role') == 'admin':
        auth._require_snapshot_access(session, action='admin')
        return
    if session.get('legacy') or session.get('correction_scope') not in ('team', 'unit'):
        raise auth.AccessDenied('无首件作废权限')
    _require_enabled(session.get('unit_code'))
    auth._require_snapshot_access(session, row['unit_code'], 'quality', action='correct')
    if session['correction_scope'] == 'team' and session['team_id'] != row['team_id']:
        raise auth.AccessDenied('无权作废其他班组首件记录')


@database.business_serialized
def void(session_id, request_id, record_uid, reason):
    session = auth.get_session(session_id)
    if not session:
        return _failure('SESSION_INVALID', reporting.SESSION_EXPIRED)
    if session.get('legacy'):
        raise auth.AccessDenied('首件作废需要明确账号权限')
    if not reporting.valid_request_id(request_id):
        return _failure('REQUEST_INVALID', '提交数据异常，请刷新页面后重试')
    if not reporting.valid_request_id(record_uid):
        return _failure('NOT_FOUND', '首件记录无效，请重新查询')
    if not isinstance(reason, str) or not reason.strip():
        return _failure('REASON_REQUIRED', '作废首件必须填写原因')
    if len(reason) > 1000:
        return _failure('REASON_INVALID', '作废原因最多1000字')
    payload = reporting.canonical_json(dict(action='first_article_void', account_id=session['account_id'],
        unit_code=session['unit_code'], mode=session['mode'], team_id=session['team_id'],
        record_uid=record_uid, reason=reason.strip()))
    with database.get_conn('qc') as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT * FROM first_article_checks WHERE record_uid=?', (record_uid,)).fetchone()
            if row is None:
                return _failure('NOT_FOUND', '首件记录不存在')
            _authorize_void(session, row)
            if reporting.receipt_in_other_channel('qc', request_id):
                return _failure('REQUEST_CONFLICT', '上一笔提交信息不一致，请联系管理员核查')
            replay = reporting.replay_request(conn, request_id, payload)
            if replay is not None:
                return replay
            from backend.services.restore import reconciliation_guard
            blocked = reconciliation_guard(request_id)
            if blocked:
                return blocked
            if row['voided']:
                return _failure('ALREADY_VOIDED', '该首件记录已作废')
            conn.execute('UPDATE first_article_checks SET voided=1,void_reason=?,voided_by_account_id=?, '
                'voided_by=?,voided_at=?,revision=revision+1 WHERE record_uid=?',
                (reason.strip(), session['account_id'], session['username'], now_str(), record_uid))
            from backend.services import first_article_exchange
            debt = bool(first_article_exchange.extensions(row['unit_code']))
            if debt:
                database.mark_publication(conn, row['unit_code'])
            response = dict(ok=True, saved=True, record_uid=record_uid, record_id='first_article:'+record_uid,
                revision=row['revision']+1, first_article=status(conn, row['card_op_id'], row['unit_code']))
            reporting.save_receipt(conn, request_id, payload, response)
            conn.commit()
            if debt:
                from backend.services.publication import request_publication
                request_publication(row['unit_code'])
            return response
        except database.sqlite3.Error as exc:
            exc.code = 'persistence_failed'
            raise
        finally:
            if conn.in_transaction:
                conn.rollback()
