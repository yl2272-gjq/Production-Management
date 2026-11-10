"""Machining reference capacity display, using all current members of the existing group."""
import math
import re
from datetime import datetime, timezone, timedelta
from backend.capacity_contract import calculate
from backend.protocol_time import parse_time

BEIJING = timezone(timedelta(hours=8))


def instant(value):
    if not isinstance(value, str) or not re.match(r'^\d{4}-\d\d-\d\d[T ]\d\d:\d\d', value):
        return None
    try:
        # Exchange timestamps use the shared parser (Python 3.8 fractional seconds).
        if re.search(r'(?:Z|[+-]\d\d:\d\d)$', value):
            text=value.replace(' ','T')
            text=re.sub(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d)(?=Z|[+-])',r'\1:00',text)
            return parse_time(text)
        dt = datetime.fromisoformat(value)
        return (dt.replace(tzinfo=BEIJING) if dt.tzinfo is None else dt).astimezone(BEIJING)
    except (ValueError, OverflowError):
        return None


def period(row):
    a, b = instant(row.get('start_at')), instant(row.get('end_at'))
    return (a, b) if a is not None and b is not None and b > a else None


def finish(row, capacity):
    span = period(row)
    if span is None:
        return '时间待核查'
    days = (span[1].date() - span[0].date()).days
    if days == 0:
        return '当日完成'
    if days == 1:
        return '次日完成'
    if capacity is None:
        return '日产量未接入'
    if capacity['status'] != 'ok':
        return '工时待核查'
    return '预计 %.1f 件/天' % capacity['daily_capacity']


def build_display(rows, capacities):
    arrangements = []
    seen = {}
    for row in rows:
        if row['state'] != 'assigned':
            continue
        cap = capacities.get(row['plan_item_id'])
        span = period(row)
        rate = cap['daily_capacity'] if cap and cap['status'] == 'ok' else None
        # Unknown capacity cannot prove duplicate physical capacity.
        identity = (row.get('machine_id'), span, rate) if rate is not None and span else ('unknown', row['plan_item_id'])
        if identity in seen:
            seen[identity]['plan_item_ids'].append(row['plan_item_id'])
            continue
        result = dict(machine_id=row.get('machine_id'), machine_name=row.get('machine_name'),
                      start_at=span[0].isoformat() if span else row.get('start_at'),
                      end_at=span[1].isoformat() if span else row.get('end_at'),
                      daily_capacity=rate, text=finish(row, cap), plan_item_ids=[row['plan_item_id']],
                      capacity_status=cap['status'] if cap else 'not_connected',
                      long_period=bool(span and (span[1].date()-span[0].date()).days >= 2))
        if cap and cap['status'] != 'ok':
            result['hours_warning'] = '工时待核查'
        arrangements.append(result)
        seen[identity] = result
    arrangements.sort(key=lambda a: (a['start_at'] or '', str(a['machine_id']), a['plan_item_ids'][0]))
    unknown_time=any(period(a) is None for a in arrangements)
    events = {}
    for i, a in enumerate(arrangements):
        span = period(a)
        if span and a['machine_id']:
            events.setdefault(span[0], [set(), set()])[0].add(i)
            events.setdefault(span[1], [set(), set()])[1].add(i)
    active = set()
    intervals = []
    times = sorted(events)
    previous_signature = None
    for n, start in enumerate(times[:-1]):
        active.difference_update(events[start][1])
        active.update(events[start][0])
        end = times[n+1]
        current = [arrangements[i] for i in sorted(active)]
        machines = {}
        for a in current:
            machines.setdefault(a['machine_id'], []).append(a)
        conflict = any(len(v) > 1 for v in machines.values())
        if not conflict and (len(machines) < 2 or not any(a['long_period'] for a in current)):
            previous_signature = None
            continue
        status = 'machine_overlap' if conflict else 'incomplete' if unknown_time or any(a['daily_capacity'] is None for a in current) else 'ok'
        rate = None
        if status == 'ok':
            try:
                rate = math.fsum(a['daily_capacity'] for a in current)
                if not math.isfinite(rate):
                    status, rate = 'incomplete', None
            except OverflowError:
                status = 'incomplete'
        text = ('设备安排重叠，合计待核查' if status == 'machine_overlap' else
                '并行期间数据不全，合计待核查' if status == 'incomplete' else
                '并行期间合计预计 %.1f 件/天' % rate)
        signature = (status, tuple(sorted((str(a['machine_id']), repr(a['daily_capacity']), a['capacity_status'])
                                          for a in current)), rate)
        refs = sorted({i for a in current for i in a['plan_item_ids']})
        if intervals and previous_signature == signature and intervals[-1]['end_at'] == start.isoformat():
            intervals[-1]['end_at'] = end.isoformat()
            intervals[-1]['plan_item_ids'] = sorted(set(intervals[-1]['plan_item_ids']) | set(refs))
        else:
            intervals.append(dict(start_at=start.isoformat(), end_at=end.isoformat(), machine_ids=sorted(machines),
                                  daily_capacity=rate, status=status, text=text, plan_item_ids=refs))
        previous_signature = signature
    warnings = ['存在时间待核查安排，合计待核查'] if unknown_time else []
    if any(a.get('hours_warning') for a in arrangements):
        warnings.append('存在工时待核查安排')
    return dict(arrangements=arrangements, intervals=intervals, warnings=warnings,
                note='按每天21小时连续加工估算；并行合计为同时加工时的参考能力，不代表实际报工或区间内每日产量。')
