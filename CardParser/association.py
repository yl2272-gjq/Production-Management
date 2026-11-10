"""Only bind operations supported by source position and matching business identity."""
from copy import deepcopy
from collections import Counter
from exchange_v1 import normalize_key, make_card_op_id


def associate_operations(card, qr_items):
    sfc = normalize_key(card['sfc'])
    location = card.get('source_location', {})
    errors, bindings = [], []
    def error(code, reason, seq=None, qr=None):
        errors.append(dict(location, sfc=sfc, seq=seq, code=code, reason=reason,
                           qr_location=(qr or {}).get('source_location')))
    candidates, foreign = [], []
    for q in qr_items:
        p = q.get('source_location') or {}
        d = q.get('data') or {}
        if p.get('sheet_index') != location.get('sheet_index'):
            if isinstance(d,dict) and isinstance(d.get('productionOrderCode'),str) and normalize_key(d['productionOrderCode'])==sfc:
                foreign.append(q)
            continue
        if not isinstance(d, dict) or any(not isinstance(d.get(key), str) or not normalize_key(d[key])
                                       for key in (('productionOrderCode','workingProcedureCode') if q.get('kind')=='op'
                                                   else ('materialCode',) if q.get('kind')=='material' else ())):
            error('invalid_qr_payload','二维码业务字段类型或值无效',qr=q)
            continue
        if d.get('materialCode') not in (None,'') and not isinstance(d['materialCode'],str):
            error('invalid_qr_payload','二维码物料代码类型无效',qr=q)
            continue
        if q.get('kind') == 'material':
            if normalize_key(d.get('materialCode', '')) != card['material_code']:
                error('material_mismatch', '物料码与卡面物料代码不一致', qr=q)
            continue
        if q.get('kind') != 'op':
            if p.get('row', -1) >= 7 or p.get('evidence') != 'xls_client_anchor':
                error('undecodable_qr', '图片无法解码或不是有效工序二维码', qr=q)
            continue
        if normalize_key(d.get('productionOrderCode', '')) != sfc:
            error('sfc_mismatch', '码上订单号与卡头生产订单号不一致', qr=q)
            continue
        candidates.append(q)
    if not candidates:
        for q in foreign: error('sheet_mismatch','同SFC二维码仅出现在其他sheet，无法确认归属',qr=q)
    codes = Counter(normalize_key(q['data']['workingProcedureCode']) for q in candidates)
    used = set()
    for op in card['operations']:
        seq = op['seq']
        pos = op.get('source_location') or {}
        matches = [q for q in candidates if
                   (q.get('source_location') or {}).get('evidence') == 'xls_client_anchor' and
                   (q['source_location'].get('row'), q['source_location'].get('column')) ==
                   (pos.get('row'), (pos.get('column', -100) + 5))]
        if len(matches) != 1:
            error('ambiguous_position' if matches else 'missing_qr',
                  '同一工序位置有多个二维码' if matches else '缺码或缺少可靠原件位置证据', seq)
            continue
        q = matches[0]; used.add(id(q)); d = q['data']
        code = normalize_key(d['workingProcedureCode'])
        if codes[code] > 1:
            error('duplicate_code', '同卡重复代码，扫码无法区分两道工序', seq, q)
            continue
        if d.get('materialCode') and normalize_key(d['materialCode']) != card['material_code']:
            error('material_mismatch', '工序码物料代码与卡头不一致', seq, q)
            continue
        ledger_name = (card.get('ledger', {}).get(code) or {}).get('name')
        if ledger_name:
            from cleaning import norm_name
            if norm_name(ledger_name) != op['name']:
                error('name_mismatch', '疑似错位或台账信息不一致', seq, q)
                continue
        bound = deepcopy(op)
        bound.update(sfc=sfc, procedure_code=code, card_op_id=make_card_op_id(sfc, seq, code),
                     qr_business_payload={'productionOrderCode': sfc, 'workingProcedureCode': code},
                     qr_payload_raw=deepcopy(d), qr_text_raw=q.get('text'),
                     qr_source_location=deepcopy(q.get('source_location')))
        bindings.append(bound)
    for q in candidates:
        if id(q) not in used:
            error('unbound_qr', '工序码未找到唯一对应的卡面位置', qr=q)
    return {'operations': sorted(bindings, key=lambda o:o['seq']), 'errors': errors}
