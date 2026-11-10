"""Daily machining report from cached ActualRow snapshots.

Beijing production day D = [D 08:00, D+1 08:00); day shift [08:00, 20:30), night shift [20:30, 08:00).
Only each record's own registration time counts; revision, publication and collection times never do.
Recomputed from the current snapshot on every request, so corrections, voids and repeats never accumulate.
"""
import json
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from backend.catalog_data import quantity, number
from backend.plan_capacity import instant

BEIJING = timezone(timedelta(hours=8))
DAY_START = time(8, 0)
NIGHT_START = time(20, 30)
DAILY_UNITS = ('JJ', 'HGX', 'PQ')
SHIFTS = ('day', 'night', 'all')
MEASURES = (('production', 'production', 'production_qty'),
            ('qualified', 'quality', 'qualified_qty'),
            ('scrap', 'quality', 'scrap_qty'))


def production_slot(value):
    stamp = instant(value)
    if stamp is None:
        return None
    clock = stamp.time()
    day = stamp.date() if clock >= DAY_START else stamp.date() - timedelta(days=1)
    return day, ('day' if DAY_START <= clock < NIGHT_START else 'night')


def window(day):
    start = datetime.combine(day, DAY_START, BEIJING)
    split = datetime.combine(day, NIGHT_START, BEIJING)
    end = start + timedelta(days=1)
    return dict(day=[start.isoformat(), split.isoformat()], night=[split.isoformat(), end.isoformat()],
                all=[start.isoformat(), end.isoformat()])


def _cells():
    return {s: {m: None for m, _, _ in MEASURES} for s in SHIFTS}


def _add(cells, row, shift):
    for measure, channel, field in MEASURES:
        if row['channel'] != channel:
            continue
        value = quantity(row[field])
        for s in (shift, 'all'):
            cells[s][measure] = (cells[s][measure] or Decimal(0)) + value


def _text(cells):
    return {s: {m: (number(v) if v is not None else None) for m, v in values.items()} for s, values in cells.items()}


def build_daily(cards, data, unit, day, search=None, hidden=frozenset()):
    ops = {}
    for card in cards:
        for op in card['operations']:
            if op['unit_code'] == unit:
                ops[op['card_op_id']] = (card, op)
    counts = dict(records=0, revoked_excluded=0, uncatalogued=0, bad_time=0, voided_excluded=0)
    groups = {}
    for row in data.get('rows', []):
        if row.get('unit_code') != unit or row.get('channel') not in ('production', 'quality'):
            continue
        slot = production_slot(row.get('recorded_at'))
        if slot is None:
            if not row.get('voided'):
                counts['bad_time'] += 1
            continue
        if slot[0] != day:
            continue
        if row.get('voided'):
            counts['voided_excluded'] += 1
            continue
        found = ops.get(row['card_op_id'])
        if found is None:
            counts['uncatalogued'] += 1
            continue
        card, op = found
        if card.get('lifecycle', {}).get('status', 'active') != 'active':
            counts['revoked_excluded'] += 1  # 用户确认 Q4：日报不含已撤销卡
            continue
        key = (card['task_no'], card['material_code'], op['procedure_code'])
        group = groups.setdefault(key, dict(task_no=card['task_no'], task_no_raw=card.get('task_no_raw', card['task_no']),
                                            material_code=card['material_code'], procedure_code=op['procedure_code'],
                                            drawing_nos=[], material_names=[], names=[], seqs=[], cells=_cells(), sfcs={}))
        for field, value in (('drawing_nos', card['drawing_no']), ('material_names', card['material_name']),
                             ('names', op['name']), ('seqs', op['seq'])):
            if value not in group[field]:
                group[field].append(value)
        detail = group['sfcs'].setdefault(card['sfc'], dict(cells=_cells(), records=[]))
        _add(group['cells'], row, slot[1])
        _add(detail['cells'], row, slot[1])
        detail['records'].append(dict(record_id=row['record_id'], recorded_at=row['recorded_at'], shift=slot[1],
                                      channel=row['channel'], production_qty=row['production_qty'],
                                      qualified_qty=row['qualified_qty'], scrap_qty=row['scrap_qty'], revision=row['revision']))
        counts['records'] += 1
    rows = []
    for key in sorted(groups):
        g = groups[key]
        text = ' '.join([g['task_no'], g['material_code']] + g['drawing_nos'] + g['material_names'])
        if search and search.casefold() not in text.casefold():
            continue
        details = []
        for sfc in sorted(g['sfcs']):
            d = g['sfcs'][sfc]
            details.append(dict(sfc=sfc, cells=_text(d['cells']),
                                records=sorted(d['records'], key=lambda r: (r['recorded_at'], r['record_id']))))
        rows.append(dict(task_no=g['task_no'], task_no_raw=g['task_no_raw'], material_code=g['material_code'],
                         procedure_code=g['procedure_code'], drawing_nos=g['drawing_nos'], material_names=g['material_names'],
                         names=g['names'], seqs=sorted(g['seqs']), cells=_text(g['cells']), sfc_details=details,
                         hidden_in_progress=json.dumps([g['task_no'], g['material_code']], ensure_ascii=False) in hidden))
    channels = {c['channel']: bool(c['available']) for c in data.get('coverage', []) if c.get('channel') in ('production', 'quality')}
    return dict(rows=rows, counts=counts, channels=channels, procedures=len(groups))
