"""Optional plan_capacity_v1 contract. Mirrored in the publisher; no shared runtime."""
import math

KEY = 'plan_capacity_v1'
FIELDS = {'plan_item_id', 'parts_per_fixture', 'process_minutes', 'setup_minutes', 'status', 'daily_capacity'}


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def calculate(parts, process, setup):
    if not all(finite(v) for v in (parts, process, setup)):
        return None
    if parts <= 0 or process < 0 or setup < 0 or process + setup <= 0:
        return None
    try:
        value = parts / (process + setup) * 21 * 60
    except (OverflowError, ZeroDivisionError):
        return None
    return value if finite(value) and value > 0 else None


def capacity_item(identifier, parts, process, setup):
    parts, process, setup = [v if finite(v) else None for v in (parts, process, setup)]
    value = calculate(parts, process, setup)
    return dict(plan_item_id=identifier, parts_per_fixture=parts, process_minutes=process,
                setup_minutes=setup, status='ok' if value is not None else 'invalid_hours', daily_capacity=value)


def validate(meta, rows):
    """Return ID index; absence is compatible, malformed/unknown extensions fail closed."""
    if any(k.startswith('plan_capacity_') and k != KEY for k in meta):
        raise ValueError('预计日产量扩展版本不支持')
    if KEY not in meta:
        return {}
    ext = meta[KEY]
    def invalid(reason):
        raise ValueError('预计日产量扩展无效：' + reason)
    if not isinstance(ext, dict) or set(ext) != {'version', 'daily_hours', 'items'}:
        invalid('结构不符')
    if type(ext['version']) is not int or ext['version'] != 1:
        invalid('版本不支持')
    if type(ext['daily_hours']) is not int or ext['daily_hours'] != 21:
        invalid('每天21小时口径不符')
    if not isinstance(ext['items'], list):
        invalid('明细集合不符')
    index = {}
    for item in ext['items']:
        if not isinstance(item, dict) or set(item) != FIELDS:
            invalid('明细字段不符')
        identifier = item['plan_item_id']
        if not isinstance(identifier, str) or identifier in index:
            invalid('计划项身份重复或无效')
        for key in ('parts_per_fixture', 'process_minutes', 'setup_minutes'):
            if item[key] is not None and not finite(item[key]):
                invalid('工时须为有限数值或空值')
        value = calculate(item['parts_per_fixture'], item['process_minutes'], item['setup_minutes'])
        if value is None:
            if item['status'] != 'invalid_hours' or item['daily_capacity'] is not None:
                invalid('非法工时被当作有效能力')
        elif (item['status'] != 'ok' or not finite(item['daily_capacity']) or item['daily_capacity'] <= 0
              or not math.isclose(item['daily_capacity'], value, rel_tol=1e-12, abs_tol=1e-12)):
            invalid('计算结果与本批工时不一致')
        index[identifier] = item
    ids = [r['plan_item_id'] for r in rows]
    if len(ids) != len(set(ids)) or set(index) != set(ids):
        invalid('与计划项关联不完整或错误')
    return index
