"""Historical corrections: per-channel transaction owns revision, audit and receipt."""
import json
from datetime import datetime, timezone, timedelta
from backend import auth, database
from backend.services import reporting

OWNERS = {'report': ('report', 'operation_reports'), 'qc': ('qc', 'qc_reports')}
PUBLIC_FIELDS = ('id','record_uid','revision','mapping_id','card_op_id','account_id','unit_code','mode',
                 'team','team_id','task_no','drawing_no','part_name','op_no','op_name',
                 'quantity','qualified_qty','rejected_qty','scrap_qty','reported_at','voided')


def public_record(row):
    return {key:row[key] for key in PUBLIC_FIELDS if key in row.keys()}


def locate(record_id):
    if not isinstance(record_id, str) or ':' not in record_id:
        return None
    owner, uid = record_id.split(':', 1)
    if owner not in OWNERS or not reporting.valid_request_id(uid):
        return None
    return OWNERS[owner] + (uid,)


def authorize(session, row):
    if not session or session.get('legacy'):
        raise auth.AccessDenied('需要明确账号权限')
    if not row['card_op_id']:
        raise auth.AccessDenied('历史联调记录不能作为正式卡记录更正')
    if session.get('role') == 'admin':
        return
    if session['unit_code'] != row['unit_code'] or session['mode'] != row['mode']:
        raise auth.AccessDenied('无权更正该单位或模式')
    scope = session.get('correction_scope')
    if scope == 'none' or (scope == 'team' and session['team_id'] != row['team_id']):
        raise auth.AccessDenied('无权更正该班组历史记录')


def failure(code, message):
    return dict(ok=False, code=code, message=message)


@database.business_serialized
def correct_report(session_id, request_id, record_id, expected_revision, values, reason, identity=None):
    session = auth.get_session(session_id)
    if not session:
        return failure('SESSION_INVALID', '会话已失效，请重新登录')
    if not reporting.valid_request_id(request_id):
        return failure('REQUEST_INVALID', '提交标识必须为UUID')
    if identity is not None:auth.verify_request_intent(session,identity)
    owner = locate(record_id)
    if owner is None:
        return failure('NOT_FOUND', '记录标识无效')
    key, table, uid = owner
    if not isinstance(reason, str) or not reason.strip():
        return failure('REASON_REQUIRED', '更正或撤销必须填写原因')
    if len(reason) > 1000:
        return failure('REASON_INVALID', '更正原因最多1000字')
    if type(expected_revision) is not int or expected_revision < 1:
        return failure('REVISION_INVALID', '必须提供有效记录版本')
    with database.get_conn(key) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT * FROM '+table+' WHERE record_uid=?', (uid,)).fetchone()
            if row is None:
                return failure('NOT_FOUND', '记录不存在')
            authorize(session, row)
            mapping = reporting._load_mapping(row['mapping_id'])
            if mapping is None or mapping['qty'] is None or not mapping['active']:
                return failure('CARD_INVALID', '卡数量或有效状态须核查')
            if not isinstance(values, dict) or ('voided' in values and type(values['voided']) is not bool):
                return failure('QTY_INVALID', '无效更正字段')
            voided = values.get('voided', bool(row['voided']))
            quantities = {k:v for k,v in values.items() if k != 'voided'}
            if not quantities:
                if set(values) != {'voided'}:
                    return failure('QTY_INVALID', '更正内容为空')
                numbers = dict(production_qty=row['quantity'] if key=='report' and row['mode']=='production' or row['unit_code']=='CG' else 0,
                    qualified_qty=row['qualified_qty'] if row['mode']!='production' else 0,
                    scrap_qty=row['rejected_qty'] if key=='qc' else row['scrap_qty'])
            else:
                try:
                    numbers = reporting.normalize_values(row['unit_code'], row['mode'], quantities)
                except ValueError as exc:
                    return failure('QTY_INVALID', str(exc))
            payload = reporting.canonical_json(dict(action='correct', account_id=session['account_id'],
                unit_code=session['unit_code'],mode=session['mode'],team_id=session['team_id'],
                record_id=record_id, expected_revision=expected_revision, values=numbers if quantities else {},
                voided=values.get('voided'), reason=reason.strip()))
            replay = reporting.replay_request(conn, request_id, payload)
            if reporting.receipt_in_other_channel(key, request_id):
                return failure('REQUEST_CONFLICT','提交标识属于原通道，请核查原请求')
            if replay is not None:
                return replay
            from backend.services.restore import reconciliation_guard
            blocked=reconciliation_guard(request_id)
            if blocked:return blocked
            if row['revision'] != expected_revision:
                return failure('STALE_REVISION', '记录已被他人更正，请刷新后核对')
            before = public_record(row)
            if key == 'qc':
                updates = dict(qualified_qty=numbers['qualified_qty'], rejected_qty=numbers['scrap_qty'])
            else:
                quantity = numbers['production_qty'] if row['mode']=='production' or row['unit_code']=='CG' else numbers['qualified_qty']+numbers['scrap_qty']
                updates = dict(quantity=quantity, qualified_qty=numbers['qualified_qty'], scrap_qty=numbers['scrap_qty'])
            updates.update(voided=int(voided), revision=row['revision']+1)
            conn.execute('UPDATE '+table+' SET '+','.join(k+'=?' for k in updates)+' WHERE id=?',
                         list(updates.values())+[row['id']])
            totals = reporting.effective_totals(conn, mapping, row['mode'])
            done = totals['production_qty'] if row['mode']=='production' else totals['qualified_qty']+totals['scrap_qty']
            if done > mapping['qty']:
                return failure('REMAINING_CHANGED', '更正后有效累计超过卡数量，未保存')
            after = public_record(conn.execute('SELECT * FROM '+table+' WHERE id=?', (row['id'],)).fetchone())
            changed_at = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')
            conn.execute('INSERT INTO correction_audit(record_uid,request_id,before_json,after_json,reason,account_id,username,changed_at) '
                'VALUES (?,?,?,?,?,?,?,?)', (uid, request_id, reporting.canonical_json(before), reporting.canonical_json(after),
                reason.strip(), session['account_id'], session['username'], changed_at))
            result = reporting.result_of(conn, table, row['id'], mapping, row['mode'])
            database.mark_publication(conn, row['unit_code'])
            reporting.save_receipt(conn, request_id, payload, result)
            conn.commit()
        finally:
            # Failed cap / stale / authorization / replay paths commit nothing.
            if conn.in_transaction:
                conn.rollback()
    from backend.services.publication import request_publication
    request_publication(row['unit_code'])
    return result


def audit_report(session_id, record_id):
    session = auth.get_session(session_id)
    if not session:
        return failure('SESSION_INVALID', '会话已失效，请重新登录')
    owner = locate(record_id)
    if owner is None:
        return failure('NOT_FOUND', '记录标识无效')
    key, table, uid = owner
    with database.get_db(key) as conn:
        row = conn.execute('SELECT * FROM '+table+' WHERE record_uid=?', (uid,)).fetchone()
        if row is None:
            return failure('NOT_FOUND', '记录不存在')
        authorize(session, row)
        entries = [dict(r) for r in conn.execute('SELECT * FROM correction_audit WHERE record_uid=? ORDER BY id', (uid,))]
    for entry in entries:
        entry['before'] = public_record(json.loads(entry.pop('before_json')))
        entry['after'] = public_record(json.loads(entry.pop('after_json')))
    return dict(ok=True, audit=entries)


@database.business_serialized
def history(session_id, today=False, sfc='', task_no='', mode='', state='all', date='', team='', limit=50, offset=0):
    session = auth.get_session(session_id)
    if not session:
        return failure('SESSION_INVALID', '会话已失效，请重新登录')
    if (state not in ('all','valid','voided') or mode not in ('','production','quality','direct')
            or type(limit) is not int or not 1<=limit<=100 or type(offset) is not int or offset<0):
        return failure('FILTER_INVALID','记录筛选无效')
    from backend.services.task_catalog import source_lifecycle
    with database.get_db('report') as conn:
        map_where=["source_kind='card'"];map_args=[]
        if session.get('role')!='admin':
            map_where.append('unit_code=?');map_args.append(session.get('unit_code'))
        for column,value in (('production_order_code',sfc),('task_no',task_no)):
            if value:map_where.append(column+'=?');map_args.append(value)
        mappings={r['id']:dict(r) for r in conn.execute('SELECT * FROM op_mapping WHERE '+' AND '.join(map_where),map_args)}
        states={};source_errors={};documents={}
        for mid,mapping in mappings.items():
            # Same normalized document is decoded once per card, not once per operation.
            doc_key=mapping['source_card_id'] or mapping['source_card_json']
            if doc_key not in documents:
                try: documents[doc_key]=(source_lifecycle(mapping,conn),None)
                except (ValueError,TypeError,KeyError) as exc:documents[doc_key]=('unknown','源卡证据需核查: '+str(exc))
            states[mid],source_errors[mid]=documents[doc_key]
    records = [];total_count=0;source_unknown=False;totals=dict(quantity=0,qualified_qty=0,rejected_qty=0)
    for prefix, (key, table) in OWNERS.items():
        clauses = ['card_op_id IS NOT NULL']
        args = []
        if session.get('role') != 'admin':
            clauses += ['unit_code=?', 'mode=?']
            args += [session.get('unit_code'), session.get('mode')]
            if session.get('correction_scope') != 'unit':
                clauses.append('team_id=?'); args.append(session['team_id'])
        if today:
            clauses.append("date(reported_at)=date('now','localtime')")
        for column,value in (('task_no',task_no),('mode',mode),('team',team)):
            if value:
                clauses.append(column+'=?');args.append(value)
        if date:
            clauses.append('date(reported_at)=?');args.append(date)
        if state!='all':
            clauses.append('voided=?');args.append(int(state=='voided'))
        with database.get_db(key) as conn:
            conn.create_function('r53_visible_mapping',1,lambda mid: int(mid in mappings and (not sfc or mappings[mid]['production_order_code']==sfc)))
            conn.create_function('r53_active_mapping',1,lambda mid: int(states.get(mid)=='active'))
            conn.create_function('r53_unknown_mapping',1,lambda mid: int(states.get(mid)=='unknown'))
            clauses.append('r53_visible_mapping(mapping_id)=1')
            where=' WHERE '+' AND '.join(clauses)
            total_count+=conn.execute('SELECT COUNT(*) FROM '+table+where,args).fetchone()[0]
            source_unknown=source_unknown or bool(conn.execute('SELECT 1 FROM '+table+where+' AND voided=0 AND r53_unknown_mapping(mapping_id)=1 LIMIT 1',args).fetchone())
            columns=('0','qualified_qty','rejected_qty') if key=='qc' else ('quantity','qualified_qty','scrap_qty')
            sums=conn.execute('SELECT '+','.join('COALESCE(SUM('+c+'),0)' for c in columns)+' FROM '+table+where+' AND voided=0 AND r53_active_mapping(mapping_id)=1',args).fetchone()
            for name,value in zip(totals,sums):totals[name]+=value
            # Each channel contributes at most the requested prefix; globally merge by stable keys.
            page_sql='' if today else ' LIMIT ?'
            rows = conn.execute('SELECT * FROM '+table+where+' ORDER BY reported_at DESC,id DESC'+page_sql,args+([] if today else [offset+limit])).fetchall()
        for row in rows:
            mapping=mappings.get(row['mapping_id'])
            if not mapping or sfc and mapping['production_order_code']!=sfc: continue
            record = public_record(row)
            record['sfc']=mapping['production_order_code']
            record['source_lifecycle']=states[row['mapping_id']]
            record['source_error']=source_errors[row['mapping_id']]
            record['record_id'] = prefix+':'+row['record_uid']
            record['kind'] = prefix
            try:
                authorize(session, row)
                record['can_correct'] = True
            except auth.AccessDenied:
                record['can_correct'] = False
            record['can_void'] = record['can_correct'] and not row['voided']
            records.append(record)
    records.sort(key=lambda r:(r['reported_at'],r['id'],r['kind']), reverse=True)
    return dict(ok=True,records=records if today else records[offset:offset+limit],totals=totals,
                total_count=total_count,limit=limit,offset=offset,source_unknown=source_unknown)
