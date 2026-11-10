"""JJ machine plan board from the cached plan, card and JJ actual snapshots. Display only, no write-back.

Arrangements appear only on their Beijing start date with their own leaf quantity. First article state is
judged per SFC operation (card_op_id): one valid pass marks every arrangement of that operation as started.
Unknown first article data is never shown as "planned".
"""
from datetime import timedelta
from backend.plan_capacity import instant
from backend.first_article_contract import KEY, index


def first_article_view(state):
    if not state['available']:
        failed = state['state'] in ('refresh_failed', 'unsupported') and not (state.get('details') or {}).get('not_published')
        return dict(available=False, reason='采集失败，无首件数据' if failed else '首件数据未接入')
    data = state['data']
    meta = data.get('meta', {})
    times = meta.get('source_times') if isinstance(meta.get('source_times'), dict) else {}
    if KEY in meta:
        view = index(meta[KEY])
        view.update(available=True, as_of=times.get('qc'), stale=state['state'] != 'ok', retained=False,
                    collected_at=state.get('snapshot_collected_at'))
        return view
    kept = data.get('first_article_retained')
    if kept:
        view = index(kept['ext'])
        view.update(available=True, as_of=kept.get('as_of'), stale=True, retained=True, collected_at=kept.get('collected_at'))
        return view
    return dict(available=False, reason='报工端未提供首件数据（旧版本或未启用）')


def _short(value):
    stamp = instant(value)
    return stamp.strftime('%m-%d %H:%M') if stamp else str(value)


def _status(row, found, fa):
    if row['source_kind'] != 'card':
        return 'unknown', '上机状态未知（无法关联首件）', ''
    if found is None:
        return 'unknown', '上机状态未知（卡目录未包含此工序）', ''
    if not fa['available']:
        return 'unknown', '上机状态未知（%s）' % fa['reason'], ''
    if row['card_op_id'] not in fa['covered']:
        return 'unknown', '上机状态未知（报工端尚未接收此卡工序）', ''
    state = fa['states'].get(row['card_op_id'])
    if state and state['state'] == 'passed':
        return 'started', '已上机', '首件 ' + _short(state['checked_at'])
    return 'planned', '计划上机', '首件不合格' if state else ''


def _item(row, ops, fa, start_at, end_at):
    found = ops.get(row['card_op_id']) if row['card_op_id'] else None
    card, op = found if found else (None, None)
    status, text, note = _status(row, found, fa)
    return dict(plan_item_id=row['plan_item_id'], source_kind=row['source_kind'],
                sfc=card['sfc'] if card else None,
                task_no=card.get('task_no_raw', card['task_no']) if card else None,
                drawing_no=card['drawing_no'] if card else None, part_name=card['material_name'] if card else None,
                seq=op['seq'] if op else None, op_name=op['name'] if op else None,
                procedure_code=op['procedure_code'] if op else None,
                quantity=row['quantity'], machine=row.get('machine_name') or row.get('machine_id'),
                start_at=start_at.isoformat() if start_at else row.get('start_at'),
                end_at=end_at.isoformat() if end_at else row.get('end_at'),
                end_issue=bool(start_at and (end_at is None or end_at <= start_at)),
                revoked=bool(card and card.get('lifecycle', {}).get('status', 'active') != 'active'),
                catalog_missing=row['source_kind'] == 'card' and found is None,
                status=status, status_text=text, status_note=note)


def build_machine_plan(cards, rows, fa, calendar, start, days, today):
    ops = {op['card_op_id']: (card, op) for card in cards for op in card['operations']}
    dates = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    columns = {d: dict(date=d, today=d == today.isoformat(), rest=None, items=[]) for d in dates}
    if calendar is not None:
        for d in dates:
            if d in calendar:
                columns[d]['rest'] = dict(label=calendar[d])
    unscheduled = dict(pending=0, hold=0)
    issues = []
    for row in rows:
        if row['state'] in unscheduled:
            unscheduled[row['state']] += 1
            continue
        if row['state'] != 'assigned':
            continue  # 人工完工、已删除不在上机计划显示（用户确认 Q1）
        start_at, end_at = instant(row.get('start_at')), instant(row.get('end_at'))
        item = _item(row, ops, fa, start_at, end_at)
        if start_at is None:
            issues.append(item)
            continue
        day = start_at.date().isoformat()
        if day in columns:
            columns[day]['items'].append(item)
    for column in columns.values():
        column['items'].sort(key=lambda i: (i['start_at'] or '', i['machine'] or '', i['plan_item_id']))
        column['rest_with_items'] = column['rest'] is not None and bool(column['items'])
    return dict(dates=dates, today=today.isoformat(), start=dates[0], columns=[columns[d] for d in dates],
                unscheduled=unscheduled, time_issues=issues, calendar_available=calendar is not None)
