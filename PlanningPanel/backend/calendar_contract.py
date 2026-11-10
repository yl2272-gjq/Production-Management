"""Optional plan_calendar_v1: the local rest days published with the JJ plan. Display only.

Mirrored in Dashboard; no shared runtime. Consumers never shift plans or shifts from it.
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


def build(rows):
    ext = dict(version=1, rest_days=[dict(date=d, label=label or '') for d, label in sorted(rows)])
    index(ext)
    return ext


def enabled():
    from backend.runtime_config import get_config
    return get_config().get('plan_calendar_v1_enabled') is True
