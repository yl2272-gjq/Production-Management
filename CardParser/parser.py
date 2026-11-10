# -*- coding: utf-8 -*-
"""卡面解析：从流程卡 sheet（xlrd 或同协议对象）提取订单头字段与工序行，全部经数据清洗。

真实卡布局（2026-08-31 MES 导出，已实测）：
- 订单头：第 2~5 行，「标签」在偶数列、值在标签右侧（+2），如 [5,6]生产订单备注 -> [5,8]。
  完工时间标签是英文 '[Production orderp plan end time]：'（MES 原样导出，含 typo）。
- 工序行：每行两列组（列组 0/6 交替），标签 '顺序号:30'、'工序名称:'、'计划完工数量：'；
  下方 4 行为该工序的计划开始/完工时间与工艺备注（相对偏移 +1/+2/+3 行）。
"""
import re
import math

from cleaning import CleaningLog, norm_name, parse_datetime, parse_qty, parse_seq


def _label_norm(s):
    """标签归一化：去标点/空白/英文小写，用于模糊 contains 匹配。"""
    return re.sub(r"[^0-9a-z一-鿿]", "", str(s or "").lower())


# 订单头标签规则：归一化后 contains 匹配，顺序即优先级（备注须先于订单号判断）
_HEADER_RULES = [
    ("remark", "生产订单备注"),
    ("production_order_code", "生产订单号"),
    ("quantity", "生产订单数量"),
    ("plan_start", "生产订单计划开始时间"),
    ("plan_end", "planendtime"),
    ("material_code", "物料代码"),
    ("material_name", "物料名称"),
    ("material_model", "物料型号"),
    ("material_spec", "物料规格"),
]


def is_card_sheet(sheet):
    """Count sheets containing card labels/operation rows; a cover is not a card."""
    return any('生产订单' in str(sheet.cell_value(r,c)) or parse_seq(sheet.cell_value(r,c)) is not None
               for r in range(sheet.nrows) for c in range(sheet.ncols))


def _archive(value, ctype, row=None, column=None):
    cell={'value':value,'ctype':ctype,'row':row,'column':column}
    if isinstance(value,float) and not math.isfinite(value):
        cell.update(value=str(value),raw_type='float',nonfinite=True)
    return cell


def _find_headers(sheet):
    """扫全表找订单头标签 -> 值（标签右侧第一个非空单元格）。返回 {field: (value, ctype)}。"""
    found = {}
    for r in range(sheet.nrows):
        for c in range(sheet.ncols):
            label = str(sheet.cell_value(r, c)).strip()
            if not label or label.startswith("顺序号"):
                continue
            n = _label_norm(label)
            for field, key in _HEADER_RULES:
                if key in n:
                    if field in found:
                        continue
                    for cc in range(c + 1, sheet.ncols):
                        v = sheet.cell_value(r, cc)
                        if str(v).strip():
                            # Stop at the next label: a blank remark is not the next header.
                            if str(v).strip().endswith((':','：')) and any(key in _label_norm(v) for _, key in _HEADER_RULES):
                                break
                            found[field] = (v, sheet.cell_type(r, cc), {'row':r, 'column':cc})
                            break
                    break
    return found


def parse_card_sheet(sheet, card_file, log=None, datemode=0):
    """解析一张卡：订单头字段 + 工序行（清洗动作/可疑项记入 log）。"""
    log = log or CleaningLog()
    h = _find_headers(sheet)

    def header_str(field):
        v = h.get(field, ("", 0))[0]
        return str(v).strip()

    def header_datetime(field):
        v, t = h.get(field, ("", 0))[:2]
        raw = str(v) if not isinstance(v, float) else v
        dt = parse_datetime(v, t, datemode)
        if v not in ("", None) and dt is None:
            log.yellow(field, raw, "时间无法解析")
        return dt

    quantity = parse_qty(h.get("quantity", (None, 0))[0], log=log,
                         field="生产订单数量")
    if h.get("quantity") is None:
        log.yellow("生产订单数量", None, "卡面缺少生产订单数量")

    ops = []
    operation_row_count = 0
    seen_seq = set()
    for r in range(sheet.nrows):
        for g in (0, 6):
            label = str(sheet.cell_value(r, g)).strip()
            seq = parse_seq(label)
            if seq is None:
                continue
            operation_row_count += 1
            if seq <= 0:
                log.yellow('顺序号', label, '卡面顺序号必须为正整数')
                continue
            if seq in seen_seq:
                log.yellow("顺序号", label, f"顺序号 {seq} 重复出现")
                continue
            seen_seq.add(seq)
            name = str(sheet.cell_value(r, g + 2)).strip()
            if not name:
                log.yellow("工序名称", label, f"顺序号 {seq} 无工序名称，已跳过")
                continue
            op = {
                "seq": seq,
                "name": norm_name(name),
                "name_raw": name,
                "qty": parse_qty(sheet.cell_value(r, g + 4), log=log,
                                 field="工序数量"),
                "start": parse_datetime(sheet.cell_value(r + 1, g + 2),
                                        sheet.cell_type(r + 1, g + 2), datemode),
                "end": parse_datetime(sheet.cell_value(r + 2, g + 2),
                                      sheet.cell_type(r + 2, g + 2), datemode),
                "craft_note": str(sheet.cell_value(r + 3, g + 2)).strip(),
                "source_location": {'row': r, 'column': g},
                "raw": {key: _archive(sheet.cell_value(rr, cc),sheet.cell_type(rr,cc),rr,cc) for key,rr,cc in
                        [('name',r,g+2), ('quantity',r,g+4), ('plan_start',r+1,g+2),
                         ('plan_end',r+2,g+2), ('craft_note',r+3,g+2)]},
            }
            ops.append(op)

    return {
        "card_file": card_file,
        "production_order_code": header_str("production_order_code"),
        "material_code": header_str("material_code"),
        "material_name": header_str("material_name"),
        "material_model": header_str("material_model"),
        "material_spec": header_str("material_spec"),
        "quantity": quantity,
        "remark": header_str("remark"),
        "plan_start": header_datetime("plan_start"),
        "plan_end": header_datetime("plan_end"),
        "ops": ops,
        "operation_row_count": operation_row_count,
        "raw": {key: _archive(value[0],value[1],**value[2]) for key,value in h.items()},
        "parse_issues": list(log.yellows),
    }


# PDF 兜底：文本行标签 -> 字段名
_TEXT_RULES = [
    ("remark", "生产订单备注"),
    ("production_order_code", "生产订单号"),
    ("quantity", "生产订单数量"),
    ("plan_start", "生产订单计划开始时间"),
    ("material_code", "物料代码"),
    ("material_name", "物料名称"),
    ("material_model", "物料型号"),
    ("material_spec", "物料规格"),
]


def parse_card_text(text, card_file, log=None):
    """PDF 兜底：从提取的文本行解析卡面（最佳努力，缺字段标黄）。"""
    log = log or CleaningLog()
    lines = [ln.strip() for ln in (text or "").splitlines()]

    def find_value(key):
        for ln in lines:
            m = re.search(re.escape(key) + r"[:：]\s*(.+)", ln)
            if m:
                return m.group(1).strip()
        return ""

    headers = {field: find_value(key) for field, key in _TEXT_RULES}
    quantity = parse_qty(headers.get("quantity"), log=log, field="生产订单数量")

    ops = []
    for i, ln in enumerate(lines):
        seq = parse_seq(ln)
        if seq is None:
            continue
        name = ""
        for later in lines[i + 1:i + 4]:
            m = re.search(r"工序名称[:：]\s*(.+)", later)
            if m:
                name = m.group(1).strip()
                break
        if not name:
            log.yellow("工序名称", ln, f"顺序号 {seq} 在文本中找不到工序名称")
            continue
        ops.append({"seq": seq, "name": norm_name(name), "name_raw": name,
                    "qty": None, "start": None, "end": None,
                    "craft_note": "", "source_location": {"text_line": i + 1},
                    "raw": {"quantity": _archive(None, None),
                            "name": _archive(name, None)}})

    for field, key in _TEXT_RULES:
        if not headers.get(field):
            log.yellow(key, "", "PDF 文本中找不到该字段")

    return {
        "card_file": card_file,
        "production_order_code": headers.get("production_order_code", ""),
        "material_code": headers.get("material_code", ""),
        "material_name": headers.get("material_name", ""),
        "material_model": headers.get("material_model", ""),
        "material_spec": headers.get("material_spec", ""),
        "quantity": quantity,
        "remark": headers.get("remark", ""),
        "plan_start": None,
        "plan_end": None,
        "ops": ops,
        "raw": {field: _archive(value, None) for field, value in headers.items()},
        "raw_text": text,
        "parse_issues": list(log.yellows),
    }
