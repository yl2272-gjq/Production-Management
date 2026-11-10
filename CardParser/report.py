# -*- coding: utf-8 -*-
"""导入报告渲染：per 卡工序表 + 标黄项 + 清洗动作 + 无流程卡任务（markdown 文本）。"""


def _kind_label(kind):
    return {"machining": "机加", "non_machining": "非机加",
            "material": "物料"}.get(kind, kind)


def render_report(result):
    """result = run_pipeline 输出（含 mapping/no_card_tasks/cleaning_logs/db_path/card_errors）。"""
    if result.get('draft'):
        return render_draft_report(result)
    mapping = result["mapping"]
    lines = ["# 扫码报工导入报告", ""]
    lines.append(f"- 生成时间：{mapping['generated_at']}")
    lines.append(f"- 排产库：{result['db_path']}")
    lines.append(f"- 流程卡：{len(mapping['cards'])} 张；"
                 f"标黄项：{len(mapping['warnings'])} 条；"
                 f"无卡任务：{len(result['no_card_tasks'])} 个")
    lines.append("")

    for card in mapping["cards"]:
        mat = card["material"]
        task = card["task"]
        lines.append(f"## {card['card_file']}")
        lines.append("")
        lines.append(f"- 生产订单号：{card['production_order_code']}")
        lines.append(f"- 物料：{mat['name']}（{mat['material_code']} / {mat['model']}）")
        if task["task_id"]:
            lines.append(f"- 排产任务：task_no={task['task_no']} "
                         f"（id={task['task_id']}，match={task['match']}）")
        else:
            lines.append(f"- 排产任务：未定位（match={task['match']}）")
        lines.append("")
        lines.append("| 码 | 类别 | 工序名称 | 顺序号 | op_no | operation_id | "
                     "匹配 | 标黄 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for c in card["codes"]:
            if c["kind"] == "machining":
                cells = [c["code"], _kind_label(c["kind"]), c["name"],
                         str(c["seq"]), str(c["op_no"] or ""),
                         str(c["operation_id"] or ""),
                         c["match_level"] or "", c["warning"] or ""]
            else:
                cells = [c["code"], _kind_label(c["kind"]), c["name"],
                         "", "", "", "", ""]
            lines.append("| " + " | ".join(str(x).replace("|", "\\|")
                                          for x in cells) + " |")
        lines.append("")

    lines.append("## 标黄项")
    lines.append("")
    if mapping["warnings"]:
        for w in mapping["warnings"]:
            code = f" [{w['code']}]" if w["code"] else ""
            lines.append(f"- {w['card']}{code}：{w['msg']}")
    else:
        lines.append("无。")
    lines.append("")

    lines.append("## 清洗动作")
    lines.append("")
    for fname, log in sorted(result["cleaning_logs"].items()):
        if log is None:
            continue
        lines.append(f"### {fname}")
        lines.append("")
        if log.actions:
            for a in log.actions:
                lines.append(f"- {a['field']}：`{a['raw']}` → `{a['cleaned']}`"
                             f"（{a['note']}）" if a["note"]
                             else f"- {a['field']}：`{a['raw']}` → `{a['cleaned']}`")
        else:
            lines.append("无清洗动作。")
        for y in log.yellows:
            lines.append(f"- ⚠ {y['field']}：`{y['raw']}` → {y['note']}")
        lines.append("")

    lines.append("## 无流程卡任务")
    lines.append("")
    if result["no_card_tasks"]:
        for t in result["no_card_tasks"]:
            lines.append(f"- 任务 {t['id']}：{t.get('task_no')} / "
                         f"{t.get('drawing_no')} / {t.get('part_name')}")
    else:
        lines.append("无。")
    lines.append("")

    lines.append("## 解析失败")
    lines.append("")
    if result.get("card_errors"):
        for e in result["card_errors"]:
            lines.append(f"- {e['card']}：{e['error']}")
    else:
        lines.append("无。")
    lines.append("")
    return "\n".join(lines)


def render_draft_report(result):
    def cell(value): return str(value if value is not None else '').replace('|','\\|').replace('\n','<br>')
    counts=result['counts']
    lines=['# 流程卡草稿解析报告','', '- 批次：'+result['batch_id'],
           '- 生成时间：'+result['generated_at'],
           '- 草稿未发布，部门确认与累计登记由后续步骤处理。',
           '- 计数：'+json_counts(counts),'',
           '| 文件 / sheet | SFC | 状态 | 卡面工序 | 工序码 | 已绑定 | 问题数 |',
           '| --- | --- | --- | --- | --- | --- | --- |']
    for c in result['cards']+result.get('conflicts',[]):
        p=c['source_location']; n=c['counts']
        lines.append('| '+' | '.join(cell(v) for v in [p['file']+' / '+p['sheet'],c['sfc'],c['status'],
                      n['card_operations'],n['operation_qrs'],n['bound_operations'],len(c['errors'])])+' |')
    lines.extend(['','## 可定位的解析失败与待核查',''])
    for e in result['errors']:
        lines.append('- '+cell(e.get('file'))+' / '+cell(e.get('sheet'))+' / '+cell(e.get('sfc'))+
                     ' / 序号 '+cell(e.get('seq'))+'：'+e['reason']+' ('+e['code']+')')
    if not result['errors']: lines.append('无。')
    lines.extend(['','## 重复输入',''])
    for d in result.get('duplicates',[]): lines.append('- '+d['sfc']+'：'+cell(d['source_location']))
    if not result.get('duplicates'): lines.append('无。')
    lines.append('')
    return '\n'.join(lines)


def json_counts(counts):
    return '；'.join('%s=%s'%(k,v) for k,v in counts.items())
