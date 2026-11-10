# -*- coding: utf-8 -*-
"""数据清洗原语：数量/时间/括号/名称归一化/中文数字/顺序号 + 清洗日志。

所有清洗动作记入 CleaningLog（导入报告素材）；可疑项（标黄）单独收集。
"""
import re
import math
from datetime import datetime

import xlrd

_CN_DIGITS = "零一二三四五六七八九"


class CleaningLog:
    """清洗动作与标黄项的收集器。"""

    def __init__(self):
        self.actions = []   # {field, raw, cleaned, note}
        self.yellows = []   # {field, raw, note} 可疑项，报告中标黄

    def add(self, field, raw, cleaned, note=""):
        self.actions.append({
            "field": field, "raw": raw, "cleaned": cleaned, "note": note,
        })

    def yellow(self, field, raw, note):
        if isinstance(raw,float) and not math.isfinite(raw): raw=str(raw)
        self.yellows.append({"field": field, "raw": raw, "note": note})


def parse_qty(value, log=None, field=None):
    """数量清洗：'12.000000件' -> 12；'12.5件' -> 12.5；非法 -> None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = value
    elif isinstance(value, str):
        m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(?:件)?\s*$", value)
        if not m:
            if log is not None and value.strip():
                log.yellow(field or "数量", value, "无法解析为数量")
            return None
        v = float(m.group(1))
    else:
        return None
    if not math.isfinite(v) or v < 0:
        if log is not None:
            log.yellow(field or '数量', value, '数量必须是非负有限值')
        return None
    if v == int(v):
        v = int(v)
    if log is not None:
        log.add(field or "数量", value, v)
    return v


def parse_datetime(value, cell_type, datemode=0):
    """时间序列值 -> 'YYYY-MM-DDTHH:MM:SS'；文本（2025/9/23 8:58:34）或 Excel 序列。"""
    if value is None or value == "":
        return None
    dt = None
    if cell_type == xlrd.XL_CELL_DATE:
        try:
            dt = xlrd.xldate.xldate_as_datetime(value, datemode)
        except Exception:
            return None
    elif isinstance(value, str):
        try:
            dt=datetime.fromisoformat(value.strip())
            fraction=re.search(r'(?:T| )\d{2}:\d{2}:\d{2}[.,](\d+)',value)
            if fraction:
                seconds=dt.replace(microsecond=0).isoformat(timespec='seconds')
                return seconds[:19]+'.'+fraction.group(1)+seconds[19:]
            return dt.isoformat(timespec='seconds')
        except ValueError:
            pass
        m = re.fullmatch(r"\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s+(\d{1,2}):(\d{2}):(\d{2})\s*",
                     value)
        if m:
            y, mo, d, h, mi, s = (int(g) for g in m.groups())
            try:
                dt = datetime(y, mo, d, h, mi, s)
            except ValueError:
                return None
    if dt is None:
        return None
    return dt.isoformat(timespec="seconds")


def db_time_to_iso(value):
    """排产库时间 '2026-08-31 10:33' -> 契约格式 '2026-08-31T10:33'。"""
    if not value:
        return None
    return str(value).replace(" ", "T", 1)


def norm_name(s):
    """名称归一化：去所有空白 + 全角括号转半角。"""
    s = re.sub(r"\s+", "", str(s or ""))
    s = s.replace("（", "(").replace("）", ")")
    return s


def cn_num(n):
    """阿拉伯数字 -> 中文数字：4->四, 10->十, 11->十一, 25->二十五。

    超出中文数字表达范围（>99）时降级返回阿拉伯数字，保证异常顺序号不崩溃。
    """
    if n > 99:
        return str(n)
    if n < 10:
        return _CN_DIGITS[n]
    if n == 10:
        return "十"
    if n < 20:
        return "十" + _CN_DIGITS[n - 10]
    tens = _CN_DIGITS[n // 10] + "十"
    ones = _CN_DIGITS[n % 10] if n % 10 else ""
    return tens + ones


def op_no_forms(n):
    """工序号的两种写法都可能在台账出现：'3'/'四'/'八'/'十一'。返回全部候选。"""
    return {str(n), cn_num(n)}


def op_no_contains(op_no, n):
    """台账 op_no 是否表示第 n 道工序（支持 '六、七' 范围写法）。"""
    s = str(op_no or "")
    if not s:
        return False
    return any(part.strip() in op_no_forms(n)
               for part in re.split(r"[、,，/]", s))


def parse_seq(label):
    """'顺序号:30' -> 30；非法 -> None。"""
    m = re.search(r"顺序号[:：]\s*(\d+)", str(label or ""))
    return int(m.group(1)) if m else None
