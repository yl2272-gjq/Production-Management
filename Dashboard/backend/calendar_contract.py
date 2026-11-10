"""Optional plan_calendar_v1 on the JJ plan package: rest days as published. Display only.

Mirrored by PlanningPanel; no shared runtime. Never used to shift plans or production shifts.
"""
from datetime import date

KEY = 'plan_calendar_v1'


def _invalid(reason):
    raise ValueError('休息日扩展无效：' + reason)


def index(ext):
    if not isinstance(ext, dict) or set(ext) != {'version', 'rest_days'}:
        _invalid('结构不符')
    if type(ext['version']) is not int or ext['version'] != 1:
        _invalid('版本不支持')
    if not isinstance(ext['rest_days'], list):
        _invalid('集合不符')
    result = {}
    previous = None
    for day in ext['rest_days']:
        if not isinstance(day, dict) or set(day) != {'date', 'label'}:
            _invalid('字段不符')
        text = day['date']
        try:
            parsed = date.fromisoformat(text) if isinstance(text, str) and len(text) == 10 else None
        except ValueError:
            parsed = None
        if parsed is None or parsed.isoformat() != text:
            _invalid('日期无效')
        if previous is not None and text <= previous:
            _invalid('日期须升序且唯一')
        if not isinstance(day['label'], str):
            _invalid('标签无效')
        result[text] = day['label']
        previous = text
    return result


def validate(meta):
    if any(k.startswith('plan_calendar_') and k != KEY for k in meta):
        raise ValueError('休息日扩展版本不支持')
    return index(meta[KEY]) if KEY in meta else None
