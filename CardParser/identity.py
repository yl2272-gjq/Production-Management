"""Normalize card business fields from archived source values; no scheduler lookup."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
import hashlib
import json
from exchange_v1 import normalize_key
from cleaning import norm_name

SHANGHAI = timezone(timedelta(hours=8))

def canonical_quantity(value):
    if value is None or isinstance(value, bool):
        raise ValueError('缺少有效数量')
    text = normalize_key(str(value))
    if text.endswith('件'): text = text[:-1]
    if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', text):
        raise ValueError('数量格式无效')
    try: number = Decimal(text)
    except InvalidOperation: raise ValueError('数量格式无效')
    if not number.is_finite() or number <= 0:
        raise ValueError('卡/工序数量必须是大于零的有限值')
    text = format(number, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text

def canonical_time(value):
    if value in (None, ''): return None
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None: dt = dt.replace(tzinfo=SHANGHAI)
    dt = dt.astimezone(SHANGHAI)
    fraction=re.search(r'(?:T| )\d{2}:\d{2}:\d{2}[.,](\d+)',str(value))
    seconds=dt.replace(microsecond=0).isoformat(timespec='seconds')
    digits=fraction.group(1).rstrip('0') if fraction else ''
    return seconds[:19]+('.'+digits if digits else '')+seconds[19:]

def _raw(obj, key, fallback):
    return obj.get('raw', {}).get(key, {}).get('value', obj.get(fallback))

def cell_text(value):
    """Plain Excel scalar text; archive retains original value and cell type."""
    if value is None: return ''
    if isinstance(value, float) and value.is_integer(): return str(int(value))
    return str(value)


def card_field_errors(card):
    """V1 producer field gate, also used for persisted drafts before confirmation."""
    errors=[]
    def error(code, reason, seq=None):
        errors.append(dict(card.get('source_location') or {}, sfc=card.get('sfc'),
                           seq=seq, code=code, reason=reason))
    for field in ('sfc','task_no_raw','task_no','material_code','drawing_no','material_name'):
        value=card.get(field)
        if not isinstance(value,str) or not value.strip():
            error('missing_'+field, '卡字段缺失或类型无效: '+field)
    for field in ('sfc','task_no','material_code','drawing_no'):
        value=card.get(field)
        if isinstance(value,str) and normalize_key(value)!=value:
            error('invalid_'+field, '卡身份未规范化: '+field)
    if isinstance(card.get('task_no_raw'),str) and normalize_key(card['task_no_raw'])!=card.get('task_no'):
        error('invalid_task_no', '完整任务号不一致')
    for field in ('material_name','material_spec'):
        value=card.get(field,'')
        if not isinstance(value,str) or norm_name(value)!=value:
            error('invalid_'+field,'卡名称/规格未规范化: '+field)
    def times(obj,seq=None):
        for field in ('plan_start_at','plan_end_at'):
            try:
                if canonical_time(obj.get(field))!=obj.get(field):
                    raise ValueError('时间未规范化: '+field)
            except (ValueError,TypeError) as exc: error('invalid_time',str(exc),seq)
    times(card)
    def quantity(value, seq=None):
        try:
            if not isinstance(value,str) or canonical_quantity(value)!=value:
                raise ValueError('数量必须是规范十进制字符串')
            if '.' in value:
                error('non_integer_quantity', '本期登记仅支持整数卡数量，请核查，不能截断', seq)
        except ValueError as exc: error('invalid_quantity',str(exc),seq)
    quantity(card.get('quantity'))
    ops=card.get('operations')
    if not isinstance(ops,list) or not ops:
        error('missing_operations','卡面无有效工序')
        return errors
    for op in ops:
        seq=op.get('seq')
        times(op,seq)
        note=op.get('craft_note','')
        if not isinstance(note,str) or '\r' in note:
            error('invalid_craft_note','工艺备注类型或换行未规范化',seq)
        if (not isinstance(op.get('name'),str) or not op['name']
                or not isinstance(op.get('name_raw'),str) or not op['name_raw'].strip()
                or norm_name(op['name_raw'])!=op['name']):
            error('invalid_operation_name','工序名称缺失、类型无效或原文不一致',seq)
        quantity(op.get('quantity'),seq)
        if op.get('quantity')!=card.get('quantity'):
            error('quantity_mismatch','卡头与工序数量不一致',seq)
    return errors


def quarantine_sfc_conflicts(cards, conflict_sfcs=()):
    """Mark every conflicting copy; do not select a winner by input order."""
    groups={}
    for card in cards: groups.setdefault(card.get('sfc'),[]).append(card)
    conflicting=set(conflict_sfcs)
    for sfc, group in groups.items():
        if sfc and len(group)>1 and (len({c.get('content_hash') for c in group})>1
                                    or any(not c.get('content_hash') for c in group)):
            conflicting.add(sfc)
    for sfc in conflicting:
        group=groups.get(sfc,[])
        for card in group:
            issue=dict(card.get('source_location') or {},sfc=sfc,seq=None,code='sfc_conflict',
                       reason='工艺流程卡解析出现极端小概率问题：请联系刘亚邦')
            if issue not in card.setdefault('errors',[]): card['errors'].append(issue)
            card['status']='quarantined'
            card['differences']=[dict(source_location=other.get('source_location'),fields={
                k:{'current':card.get(k),'other':other.get(k)} for k in
                ('task_no','material_code','drawing_no','material_name','quantity','material_spec',
                 'plan_start_at','plan_end_at','operations') if card.get(k)!=other.get(k)})
                for other in group if other is not card]
    return conflicting

def normalize_card(source):
    location = deepcopy(source['source_location'])
    errors = []
    def error(code, reason, seq=None): errors.append(dict(location, sfc=card['sfc'], seq=seq, code=code, reason=reason))
    card = {'card_file': source['card_file'], 'source_location':location,
            'raw':deepcopy(source.get('raw', {})), 'operations':[]}
    if 'raw_text' in source:
        card['raw_text'] = source['raw_text']
    for dest, field in [('sfc','production_order_code'), ('task_no','remark'), ('material_code','material_code'),
                        ('drawing_no','material_model')]:
        v = cell_text(_raw(source,field,field))
        card[dest+'_raw'] = v
        card[dest] = normalize_key(str(v))
    for dest,field in [('material_name','material_name'), ('material_spec','material_spec')]:
        v=_raw(source,field,field) or ''
        card[dest+'_raw']=v; card[dest]=norm_name(v)
    for field in ('sfc','task_no','material_code','drawing_no'):
        if not card[field]: error('missing_'+field, '卡头缺少'+field)
    card['quantity_raw']=_raw(source,'quantity','quantity')
    try: card['quantity']=canonical_quantity(card['quantity_raw'])
    except ValueError as e:
        card['quantity']=None; error('invalid_quantity',str(e))
    for dest,field in [('plan_start_at','plan_start'), ('plan_end_at','plan_end')]:
        card[dest+'_raw']=_raw(source,field,field)
        try:
            card[dest]=canonical_time(source.get(field))
            if card[dest+'_raw'] not in (None,'') and card[dest] is None:
                raise ValueError('卡面时间无法解析')
        except ValueError as e:
            card[dest]=None; error('invalid_time',str(e))
    for raw_op in source['ops']:
        op=deepcopy(raw_op); op['name_raw']=_raw(raw_op,'name','name_raw') or raw_op['name']
        op['name']=norm_name(op['name_raw'])
        op['quantity_raw']=_raw(raw_op,'quantity','qty')
        try:
            op['quantity']=canonical_quantity(op['quantity_raw'])
            if op['quantity'] != card['quantity']: error('quantity_mismatch','卡头与工序数量不一致',op['seq'])
        except ValueError as e:
            op['quantity']=None; error('invalid_quantity',str(e),op['seq'])
        for dest,field in [('plan_start_at','start'), ('plan_end_at','end')]:
            raw_field='plan_start' if field=='start' else 'plan_end'
            op[dest+'_raw']=_raw(raw_op,raw_field,field)
            try:
                op[dest]=canonical_time(raw_op.get(field))
                if op[dest+'_raw'] not in (None,'') and op[dest] is None: raise ValueError('工序时间无法解析')
            except ValueError as e:
                op[dest]=None; error('invalid_time',str(e),op['seq'])
        op['craft_note_raw']=_raw(raw_op,'craft_note','craft_note') or ''
        op['craft_note']=str(op['craft_note_raw']).replace('\r\n','\n').replace('\r','\n')
        op.update(unit_code=None, assignment_source=None, ledger_revision=None)
        for legacy_field in ('qty','start','end'): op.pop(legacy_field,None)
        card['operations'].append(op)
    if not source['ops']: error('missing_operations','卡面无有效工序')
    errors.extend(card_field_errors(card))
    for issue in source.get('parse_issues',[]):
        error('card_parse_issue', str(issue['note']))
    return card, errors


def card_fingerprint(card):
    """V1 fixed business array; exclude source/style/assignment and QR flags."""
    values=[normalize_key(card[k]) for k in ('sfc','task_no','material_code','drawing_no')]
    values.extend([norm_name(card['material_name']),canonical_quantity(card['quantity']),
                   norm_name(card.get('material_spec','')),canonical_time(card.get('plan_start_at')),
                   canonical_time(card.get('plan_end_at'))])
    operations=[]
    for op in sorted(card['operations'],key=lambda o:o['seq']):
        payload=op['qr_business_payload']
        operations.append([op['seq'],normalize_key(op['procedure_code']),norm_name(op['name']),
                           canonical_quantity(op['quantity']),canonical_time(op.get('plan_start_at')),
                           canonical_time(op.get('plan_end_at')),
                           op.get('craft_note','').replace('\r\n','\n').replace('\r','\n'),
                           {k:normalize_key(payload[k]) for k in ('productionOrderCode','workingProcedureCode')}])
    values.append(operations)
    return hashlib.sha256(json.dumps(values,ensure_ascii=False,sort_keys=True,
                         separators=(',',':'),allow_nan=False).encode('utf-8')).hexdigest()
