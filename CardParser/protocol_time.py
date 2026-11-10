"""Protocol Time validation/comparison/output only; never clean card bodies."""
import re
from datetime import datetime, timezone, timedelta


def parse_time(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', value):
        raise ValueError('协议时间须为带时区ISO时间（最多六位小数秒）')
    text = value[:-1]+'+00:00' if value.endswith('Z') else value
    # Python 3.8 accepts only 3/6 fractional digits; padding is a parse view only.
    text = re.sub(r'\.(\d{1,6})(?=[+-])', lambda m: '.'+m.group(1).ljust(6,'0'), text)
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError('协议时间缺时区')
    return stamp.astimezone(timezone(timedelta(hours=8)))


def protocol_time(value):
    stamp = parse_time(value)
    seconds = stamp.replace(microsecond=0).isoformat(timespec='seconds')
    fraction = ('%06d' % stamp.microsecond).rstrip('0')
    return seconds[:19]+('.'+fraction if fraction else '')+seconds[19:]
