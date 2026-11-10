# -*- coding: utf-8 -*-
"""任务定位与工序匹配。

任务定位（设计文档第 5 节第 2 步）：
- 倒向匹配：用排产库全部 task_no 逐个 contains 检查卡「生产订单备注」文本，
  命中且库中真实存在才接受；task_no 命中多任务时用物料型号（drawing_no）消歧。
- 未命中 → 降级按物料型号匹配并标黄。

工序匹配（设计文档第 5 节第 3 步，多因子分层 L1~L4）：
- 候选 = 任务下 op_no 表示第 seq//10 道工序的 operations（含中文数字 四/七/八/十一）。
- L1：候选内名称（归一化后）精确相等；
- L2：候选内名称模糊相等（去括号内容相等 / 互相包含）；
- L3：候选唯一但名称不一致（标黄：名称不一致）；
- L4：顺序号无候选，全任务按名称匹配（标黄：仅名称匹配）；
- 全部失败 → 未匹配（operation_id=None，待人工下拉选）。
- 一码多工序（候选多于一道，如台账重复行）：标黄「一码对应多道工序」，不阻塞。
"""
import re

from cleaning import norm_name, op_no_contains

MULTI_OP_MSG = "一码对应多道工序：op {ids}（台账重复行所致，待用户处理）"


def classify_code_prefix(code):
    """工序代码前缀：CNC=CNC、ZC=钻床、GX=非机加、ZJ=检验；未知 -> None。"""
    m = re.match(r"([A-Za-z]+)", code or "")
    if not m:
        return None
    return m.group(1).upper() if m.group(1).upper() in ("CNC", "ZC", "GX", "ZJ") else None


def name_exact(a, b):
    """名称精确因子：归一化后相等。"""
    return norm_name(a) == norm_name(b)


def name_fuzzy(a, b):
    """名称模糊因子：去括号内容后相等，或互相包含。"""
    na, nb = norm_name(a), norm_name(b)
    strip = lambda s: re.sub(r"\([^)]*\)", "", s)
    sa, sb = strip(na), strip(nb)
    if sa and sa == sb:
        return True
    return (sa and sb) and (sa in sb or sb in sa)


def locate_task(card, tasks):
    """任务定位。返回 {task, match, note, warning}；未定位 task=None。"""
    remark = card.get("remark") or ""
    drawing = norm_name(card.get("material_model"))

    task_no_hits = [t for t in tasks
                    if t.get("task_no") and t["task_no"] in remark]
    if task_no_hits:
        drawing_hits = [t for t in task_no_hits
                        if norm_name(t.get("drawing_no")) == drawing]
        if len(drawing_hits) == 1:
            note = ("备注含任务号，库中命中；按物料型号消歧"
                    if len(task_no_hits) > 1 else "")
            warning = None
            if norm_name(drawing_hits[0].get("drawing_no")) != drawing:
                warning = "任务号命中但物料型号不一致"
            return {"task": drawing_hits[0], "match": "task_no",
                    "note": note, "warning": warning}
        if len(drawing_hits) == 0:
            if len(task_no_hits) == 1:
                return {"task": task_no_hits[0], "match": "task_no",
                        "note": "任务号唯一命中", "warning": "任务号命中但物料型号不一致"}
            return {"task": None, "match": "task_no",
                    "note": None,
                    "warning": f"任务号命中 {len(task_no_hits)} 个任务且物料型号无法消歧"}
        return {"task": None, "match": "task_no", "note": None,
                "warning": f"任务号与物料型号同时命中 {len(drawing_hits)} 个任务"}

    drawing_hits = [t for t in tasks
                    if norm_name(t.get("drawing_no")) == drawing]
    if len(drawing_hits) == 1:
        return {"task": drawing_hits[0], "match": "drawing_no",
                "note": "备注未含任务号，降级按物料型号匹配",
                "warning": "备注未含任务号，降级按物料型号匹配（请人工确认）"}
    if len(drawing_hits) > 1:
        return {"task": None, "match": "drawing_no", "note": None,
                "warning": f"物料型号命中 {len(drawing_hits)} 个任务，无法定位"}
    return {"task": None, "match": None, "note": None,
            "warning": "任务号与物料型号均未命中"}


def _expected_work_type(code):
    """码前缀对应的排产库工种：CNC -> CNC，ZC -> 钻床。"""
    prefix = classify_code_prefix(code)
    return {"CNC": "CNC", "ZC": "钻床"}.get(prefix)


def match_operation(op_row, code, task_ops):
    """单道卡工序 -> 任务下的一道排产工序（L1~L4）。

    op_row: {"seq", "name"}；code: 二维码 workingProcedureCode。
    task_ops: 该任务全部 operations（dict 列表）。
    返回 {operation_id, op_no, match_level, note, warning, candidates}。
    """
    seq_n = op_row["seq"] // 10
    name = op_row["name"]
    cands = [o for o in task_ops if op_no_contains(o.get("op_no"), seq_n)]

    note = None
    warning = None
    level = None

    def ids(o_list):
        return " / ".join(str(o["id"]) for o in o_list)

    if cands:
        exact = [o for o in cands if name_exact(o.get("op_content"), name)]
        if exact:
            level = "L1"
            picked = exact
        else:
            fuzzy = [o for o in cands if name_fuzzy(o.get("op_content"), name)]
            if len(fuzzy) == 1:
                level = "L2"
                picked = fuzzy
                note = "工序名称模糊匹配"
            elif len(cands) == 1:
                level = "L3"
                picked = cands
                warning = (f"工序名称不一致：卡「{name}」"
                           f" vs 库「{cands[0].get('op_content')}」")
            else:
                level = "L3"
                picked = []
                warning = f"顺序号命中 {len(cands)} 道工序且名称均不匹配"
    else:
        by_name = [o for o in task_ops
                   if name_exact(o.get("op_content"), name)
                   or name_fuzzy(o.get("op_content"), name)]
        if len(by_name) == 1:
            level = "L4"
            picked = by_name
            warning = "顺序号与库工序号不一致，仅按名称匹配（请人工确认）"
        else:
            picked = []
            warning = "未匹配（待人工下拉选）"

    if len(picked) > 1:
        warning = MULTI_OP_MSG.format(ids=ids(picked))
        return {"operation_id": None, "op_no": None, "match_level": level,
                "note": "一码多工序", "warning": warning,
                "candidates": picked}

    if not picked:
        return {"operation_id": None, "op_no": None, "match_level": None,
                "note": note, "warning": warning, "candidates": cands}

    hit = picked[0]
    expected = _expected_work_type(code)
    if expected and hit.get("work_type") != expected:
        wt_warning = (f"工种不一致：码 {code}（{expected}）"
                      f" vs 库 {hit.get('work_type')}")
        warning = (warning + "；" + wt_warning) if warning else wt_warning

    return {"operation_id": hit["id"], "op_no": hit.get("op_no"),
            "match_level": level, "note": note, "warning": warning,
            "candidates": picked}


def tasks_without_cards(tasks, cards):
    """无流程卡任务：drawing_no 未被任何卡覆盖的任务（设计文档第 12 节遗留事项 2）。"""
    models = {norm_name(c.get("material_model")) for c in cards}
    return [t for t in tasks if norm_name(t.get("drawing_no")) not in models]
