# -*- coding: utf-8 -*-
"""卡头规范化、原件位置核对、稳定身份和本批重复检查；只输出本地草稿。

旧映射构造函数仅保留历史行为回归，不属于新草稿或交换发布入口。
"""
import json
import os
from datetime import datetime

import xlrd

from cleaning import CleaningLog, db_time_to_iso
from db import load_scheduler
from matching import classify_code_prefix, locate_task, match_operation, tasks_without_cards
from parser import parse_card_sheet, parse_card_text, is_card_sheet
from qr_extract import extract_card_qrs, extract_pdf_text


def _legacy_build_card_mapping(card, qrs, tasks, task_ops_by_id, log):
    """历史映射的特征回归专用，不被草稿/UI/CLI调用，不属于V1接口。

    card = parser 输出；qrs = extract_card_qrs 输出；tasks = 排产库 tasks。
    返回 {"card": 契约 cards[] 元素, "warnings": 契约 warnings[] 元素（含 card/level）}。
    """
    card_warnings = []

    def warn(code, msg):
        card_warnings.append({"card": card["card_file"], "code": code,
                              "level": "warn", "msg": msg})

    # 物料码：每卡首张，识别并作物料校验（不一致标黄，以码为准）
    first = qrs[0] if qrs else None
    if first and first["kind"] == "material":
        mat_code = first["data"]["materialCode"]
        if mat_code != card["material_code"]:
            warn(mat_code, f"物料码与卡面物料代码不一致：{mat_code} "
                          f"vs {card['material_code']}")
    else:
        warn(None, "第 1 张图片不是物料码或无法解码，物料代码取卡面值")
        mat_code = card["material_code"]

    # 任务定位：备注倒向 contains 匹配，失败降级按物料型号并标黄
    loc = locate_task(card, tasks)
    task = loc["task"]
    if loc["warning"]:
        warn(None, loc["warning"])
    task_ops = task_ops_by_id.get(task["id"], []) if task else []

    codes = []
    op_qrs = qrs[1:]
    if len(op_qrs) != len(card["ops"]):
        warn(None, f"工序二维码数量（{len(op_qrs)}）与卡面工序数"
                   f"（{len(card['ops'])}）不一致")
    for op_row, q in zip(card["ops"], op_qrs):
        seq, name = op_row["seq"], op_row["name"]
        if q["kind"] != "op" or not q["data"]:
            warn(None, f"顺序号 {seq}（{name}）的二维码无法解码或非工序码，已跳过")
            continue
        code = q["data"]["workingProcedureCode"]
        if q["data"]["productionOrderCode"] != card["production_order_code"]:
            warn(code, f"码上订单号 {q['data']['productionOrderCode']} "
                       f"与卡面 {card['production_order_code']} 不一致")
        prefix = classify_code_prefix(code)
        if prefix in ("CNC", "ZC"):
            entry = {"code": code, "kind": "machining", "name": name,
                     "work_type": "CNC" if prefix == "CNC" else "钻床",
                     "seq": seq}
            if task is None:
                entry.update({"op_no": None, "operation_id": None, "qty": None,
                              "machine_no": None, "start_time": None,
                              "end_time": None, "match_level": None,
                              "warning": "任务未定位，无法匹配工序"})
                warn(code, "任务未定位，无法匹配工序")
            else:
                m = match_operation(op_row, code, task_ops)
                cand0 = m["candidates"][0] if m["candidates"] else {}
                entry.update({
                    "op_no": m["op_no"],
                    "operation_id": m["operation_id"],
                    "qty": cand0.get("quantity"),
                    "machine_no": cand0.get("machine_no"),
                    "start_time": db_time_to_iso(cand0.get("start_time")),
                    "end_time": db_time_to_iso(cand0.get("end_time")),
                    "match_level": m["match_level"],
                    "warning": m["warning"],
                })
                if m["warning"]:
                    warn(code, m["warning"])
            codes.append(entry)
        else:
            if prefix is None:
                warn(code, f"未知码前缀：{code}，按非机加处理")
            codes.append({"code": code, "kind": "non_machining", "name": name})

    # 物料码条目排在最后
    codes.append({"code": mat_code, "kind": "material",
                  "name": card["material_name"]})

    card_entry = {
        "card_file": card["card_file"],
        "production_order_code": card["production_order_code"],
        "material": {"material_code": mat_code,
                     "name": card["material_name"],
                     "model": card["material_model"]},
        "task": {"task_id": task["id"] if task else None,
                 "task_no": task.get("task_no") if task else None,
                 "match": loc["match"],
                 "warning": loc["warning"]},
        "codes": codes,
    }
    return {"card": card_entry, "warnings": card_warnings}


PHASE_EXTRACT = "提取二维码"
PHASE_CLEAN = "清洗"
PHASE_MATCH = "匹配"
PHASE_WRITE = "写文件"


class _ProgressError(Exception):
    """progress 回调自身抛出的异常（程序缺陷：不按卡失败处理，直接中止）。"""


def _notify(progress, phase, i, n):
    """触发进度回调；回调异常单独标记，避免被误记为该卡解析失败。"""
    if progress:
        try:
            progress(phase, i, n)
        except Exception as e:
            raise _ProgressError(f"progress 回调异常（{phase}）：{e}") from e


def _sheet_counts(card_paths):
    """每个文件将产生几张卡：xls 数 sheet、PDF 恒 1。

    打不开的工作簿记 1（正式解析时记入 card_errors，不在这里报错）。
    """
    counts = []
    for path in card_paths:
        k = 1
        if not path.lower().endswith(".pdf"):
            try:
                k = sum(is_card_sheet(s) for s in xlrd.open_workbook(path).sheets())
            except Exception:
                pass
        counts.append(k)
    return counts


def _legacy_split_sheet_qrs(qrs, n_ops_per_sheet):
    """历史顺序算法的特征回归专用，不被草稿/UI/CLI调用。

    MES 逐 sheet 导出：每卡先物料码后工序码；同物料代码的后续 sheet 不再打物料码
    （实测：36 sheet 工作簿 533 码 = 33 物料 + 500 工序，33 个物料码只出现在
    物料代码首次变化的卡上）。
    返回与 n_ops_per_sheet 等长的 [(material_qr_or_None, op_qrs), ...]：
    游标处若是物料码则归属本 sheet（否则 material_qr_or_None=None）；
    工序码取「本 sheet 工序数」与「到下一物料码前数量」的较小值——
    每遇到物料码即重新对齐，前一组错位不会向后传播。
    """
    groups = []
    i = 0
    for n_ops in n_ops_per_sheet:
        mat = None
        if i < len(qrs) and qrs[i]["kind"] == "material":
            mat = qrs[i]
            i += 1
        j = i
        while j < len(qrs) and qrs[j]["kind"] != "material":
            j += 1
        take = min(n_ops, j - i)
        groups.append((mat, qrs[i:i + take]))
        i += take
    return groups


def write_outputs(result, out_dir):
    """写「报工映射.json」+「导入报告.md」，返回 (json_path, md_path)。"""
    from report import render_report
    json_path = os.path.join(out_dir, "流程卡草稿.json" if result.get('draft') else "报工映射.json")
    md_path = os.path.join(out_dir, "导入报告.md")
    from runtime_config import get_config, require_access_path
    config=get_config()
    require_access_path(json_path,config,'write')
    require_access_path(md_path,config,'write')
    os.makedirs(out_dir, exist_ok=True)
    with open(json_path, "w", encoding="utf-8") as f:
        data={k:v for k,v in result.items() if k not in ('cleaning_logs','mapping','no_card_tasks','db_path','card_errors')}
        json.dump(data if result.get('draft') else result["mapping"], f, ensure_ascii=False, indent=2, allow_nan=False)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(render_report(result))
    return json_path, md_path


def parse_batch(paths, progress=None, ledger=None):
    """Parse local drafts only. The optional exact-code ledger checks names, not identity.

    Never reads scheduler databases or publishes to share_root. Invalid cards keep
    source evidence and do not prevent other cards from becoming draft candidates.
    """
    import uuid
    from association import associate_operations
    from identity import normalize_card, card_fingerprint, quarantine_sfc_conflicts, SHANGHAI
    cards, errors, logs = [], [], {}
    n = sum(_sheet_counts(paths))
    if n > 100:
        error={'file':None,'sheet':None,'sfc':None,'seq':None,'code':'batch_limit',
               'reason':'本批共%d张卡，超过100张上限，请分批解析' % n}
        return {'batch_id':str(uuid.uuid4()),'schema_version':1,'draft':True,
                'generated_at':datetime.now(SHANGHAI).isoformat(timespec='seconds'),
                'cards':[],'errors':[error],'counts':{'input_cards':n,'parsed_cards':0,
                'candidate_cards':0,'quarantined_cards':0,'duplicate_inputs':0,'conflict_inputs':0,
                'errors':1,'card_operations':0,'operation_qrs':0,'bound_operations':0},
                'duplicates':[],'conflicts':[],'limit_exceeded':True,'cleaning_logs':{}}
    index = 0
    def prepare(source, path, sheet_name, sheet_index, qrs, log):
        source['source_location'] = {'file':os.path.abspath(path), 'sheet':sheet_name, 'sheet_index':sheet_index}
        c, issues = normalize_card(source)
        if ledger is not None: c['ledger'] = ledger
        associated = associate_operations(c, qrs)
        c.pop('ledger', None)
        c['card_operations_raw'] = c['operations']
        c['operations'] = associated['operations']
        c['qr_items'] = [{k:v for k,v in q.items() if k != 'jpg'} for q in qrs
                         if (q.get('source_location') or {}).get('sheet_index') == sheet_index]
        c['counts'] = {'card_operations':source.get('operation_row_count',len(source['ops'])),
                       'qr_images':len(c['qr_items']),
                       'operation_qrs':sum(q['kind']=='op' for q in c['qr_items']),
                       'bound_operations':len(c['operations'])}
        issues.extend(associated['errors'])
        c['errors'] = issues
        c['status'] = 'quarantined' if issues else 'candidate'
        c['content_hash'] = None
        if not issues: c['content_hash'] = card_fingerprint(c)
        cards.append(c); errors.extend(issues)
        logs[os.path.abspath(path)+'::'+sheet_name] = log
    for path in paths:
        path = str(path); fname = os.path.basename(path)
        try:
            _notify(progress, PHASE_EXTRACT, index+1, n)
            qrs = extract_card_qrs(path)
            if path.lower().endswith('.pdf'):
                index += 1
                log=CleaningLog()
                _notify(progress, PHASE_CLEAN,index,n)
                source=parse_card_text(extract_pdf_text(path),fname,log)
                _notify(progress, PHASE_MATCH,index,n)
                prepare(source,path,'PDF',0,qrs,log)
                continue
            wb=xlrd.open_workbook(path)
        except _ProgressError: raise
        except Exception as e:
            errors.append({'file':os.path.abspath(path),'sheet':None,'sfc':None,'seq':None,
                           'code':'file_parse_error','reason':str(e)})
            continue
        parsed=[]
        for si,sheet in enumerate(wb.sheets()):
            if not is_card_sheet(sheet): continue
            index+=1
            try:
                log=CleaningLog(); _notify(progress,PHASE_CLEAN,index,n)
                source=parse_card_sheet(sheet,sheet.name if len(wb.sheets())>1 else fname,
                                        log,wb.datemode)
                parsed.append((source,si,sheet.name,log,index))
            except _ProgressError: raise
            except Exception as e:
                errors.append({'file':os.path.abspath(path),'sheet':sheet.name,'sfc':None,'seq':None,
                               'code':'card_parse_error','reason':str(e)})
        for source,si,name,log,i in parsed:
            _notify(progress,PHASE_MATCH,i,n)
            prepare(source,path,name,si,qrs,log)
    by_material={}
    for c in cards:
        by_material.setdefault(c['material_code'],[]).append(c)
    for material,group in by_material.items():
        if material and len({c['drawing_no'] for c in group})>1:
            for c in group:
                e=dict(c['source_location'],sfc=c['sfc'],seq=None,code='drawing_conflict',
                       reason='同物料代码关联冲突图号，需核查')
                c['errors'].append(e); errors.append(e); c['status']='quarantined'; c['content_hash']=None
    inputs = cards
    conflicting=quarantine_sfc_conflicts(inputs)
    for c in inputs:
        for issue in c['errors']:
            if issue not in errors: errors.append(issue)
    cards,duplicates,conflicts,by_sfc = [],[],[],{}
    for c in inputs:
        if c['sfc'] in conflicting:
            if c['sfc'] not in by_sfc:
                cards.append(c); by_sfc[c['sfc']]=c
            else: conflicts.append(c)
            continue
        first=by_sfc.get(c['sfc'])
        if first and first['content_hash'] and c['content_hash']:
            duplicates.append({'sfc':c['sfc'],'source_location':c['source_location'],
                               'first_source_location':first['source_location'],'content_hash':c['content_hash']})
            continue
        cards.append(c)
        if c['content_hash']: by_sfc[c['sfc']]=c
    counts={'input_cards':n,'parsed_cards':len(inputs),'candidate_cards':sum(c['status']=='candidate' for c in cards),
            'quarantined_cards':sum(c['status']=='quarantined' for c in cards), 'errors':len(errors),
            'duplicate_inputs':len(duplicates),'conflict_inputs':len(conflicts),
            'card_operations':sum(c['counts']['card_operations'] for c in inputs),
            'operation_qrs':sum(c['counts']['operation_qrs'] for c in inputs),
            'bound_operations':sum(c['counts']['bound_operations'] for c in inputs)}
    _notify(progress,PHASE_WRITE,n,n)
    return {'batch_id':str(uuid.uuid4()),'schema_version':1,'draft':True,
            'generated_at':datetime.now(SHANGHAI).isoformat(timespec='seconds'),
            'cards':cards,'errors':errors,'counts':counts,'cleaning_logs':logs,
            'duplicates':duplicates,'conflicts':conflicts,'limit_exceeded':False}


def run_pipeline(card_paths, db_path=None, progress=None, ledger=None):
    """Compatibility wrapper for UI/CLI; db_path is retained but never read."""
    result=parse_batch(card_paths,progress=progress,ledger=ledger)
    projection=[]
    for c in result['cards']:
        projection.append({'card_file':c['card_file'],'production_order_code':c['sfc'],
                           'material':{'material_code':c['material_code'],'name':c['material_name'],'model':c['drawing_no']},
                           'task':{'task_id':None,'task_no':c['task_no'],'match':'card_header','warning':None},
                           'codes':[{'code':o['procedure_code'],'kind':'operation','name':o['name'],'seq':o['seq'],
                                     'qty':o['quantity'],'card_op_id':o['card_op_id'],'sfc':o['sfc']} for o in c['operations']]})
    result['mapping']={'version':1,'generated_at':result['generated_at'],'draft':True,'cards':projection,
                       'warnings':[{'card':e.get('sheet') or os.path.basename(e['file'] or '批次'), 'code':e['code'],
                                    'level':'warn','msg':e['reason']} for e in result['errors']]}
    result.update(no_card_tasks=[],db_path=None,
                  card_errors=[{'card':e.get('sheet') or os.path.basename(e['file'] or '批次'),'error':e['reason']} for e in result['errors']])
    return result
