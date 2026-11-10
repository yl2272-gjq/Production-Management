"""Card catalog validation and imported-batch presentation, Python 3.8+."""
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation, localcontext
from backend.exchange_v1 import normalize_key, make_card_op_id, validate_card_projection
from backend.exchange_v2 import card_projection

UNITS = ('JJ', 'HGX', 'PQ', 'CG', 'ZL')

def quantity(value, positive=False):
    if not isinstance(value, str) or not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?', value):
        raise ValueError('数量必须是规范十进制字符串')
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ValueError('数量无效')
    if not result.is_finite() or result < 0 or (positive and result == 0):
        raise ValueError('数量必须是非负有限值，卡量必须大于零')
    return result

def number(value):
    text = format(value, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text

def validate_catalog(package):
    if 'packages' not in package:
        raise ValueError('卡目录必须来自六包总指针')
    roles = {}
    for part in package['packages']:
        if len(part['files']) != 1:
            raise ValueError('卡及任务包必须各含一份JSON')
        path, raw = next(iter(part['files'].items()))
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] != part['manifest']['schema_version']:
            raise ValueError('卡及任务内容版本不支持')
        role = 'catalog' if path.startswith('流程卡目录/versions/') else data.get('unit_code')
        prefix = '流程卡目录/versions/' if role == 'catalog' else '生产任务/%s/versions/' % role
        if role not in ('catalog',) + UNITS or role in roles or not path.startswith(prefix):
            raise ValueError('六包路径角色重复或不符')
        roles[role] = data
    if set(roles) != set(('catalog',) + UNITS):
        raise ValueError('缺少卡目录或五单位任务')
    cards = roles['catalog'].get('cards')
    if not isinstance(cards, list):
        raise ValueError('卡目录格式无效')
    sfcs, ids = set(), set()
    expected = {u: {} for u in UNITS}
    schema=package['pointer']['schema_version']
    cards = [card_projection(c,schema) if schema==2 else validate_card_projection(c) for c in cards]
    for card in cards:
        if card['sfc'] in sfcs: raise ValueError('重复SFC')
        sfcs.add(card['sfc'])
        for op in card['operations']:
            if op['card_op_id'] in ids: raise ValueError('重复卡工序身份')
            ids.add(op['card_op_id'])
            expected[op['unit_code']].setdefault(card['sfc'], []).append(op['card_op_id'])
    pointer = package['pointer']
    for unit in UNITS:
        data = roles[unit]
        if (data.get('task_publication_id') != pointer['publication_id'] or type(data.get('task_generation')) is not int
                or data['task_generation'] != pointer['generation']):
            raise ValueError('单位任务版本不符')
        actual = {}
        for item in data.get('cards', []):
            if not isinstance(item, dict) or item.get('sfc') in actual or not isinstance(item.get('card_op_ids'), list):
                raise ValueError('单位卡引用无效')
            actual[item['sfc']] = item['card_op_ids']
        if actual != expected[unit]:
            raise ValueError('单位任务与完整路线不一致: ' + unit)
    return dict(cards=cards)

def total(values):
    values = list(values)
    with localcontext() as ctx:
        ctx.prec = 32 + sum(len(v.as_tuple().digits) + abs(v.as_tuple().exponent) for v in values)
        return sum(values, Decimal(0))

def _covered(source, channel, identity):
    if '_coverage_index' in source:
        return identity in source['_coverage_index'].get(channel,set())
    for c in source.get('coverage', []):
        ids = c.get('covered_card_op_ids')
        if ids is None: ids = json.loads(c['covered_card_op_ids_json'])
        if c['channel'] == channel and c['available'] == 1 and c['status'] in ('ok','refresh_failed') and identity in ids:
            return True
    return False

def _actual_detail(source, unit, identity, required):
    channel = 'quality' if unit in UNITS[:3] else 'direct'
    known = _covered(source, channel, identity)
    production_known = unit in UNITS[:3] and _covered(source, 'production', identity)
    records = source['_record_index'].get((unit,identity),[])
    qs = [r for r in records if r['channel'] == channel]
    ps = [r for r in records if r['channel'] == ('production' if unit in UNITS[:3] else 'direct')]
    qual = total(quantity(r['qualified_qty']) for r in qs)
    scrap = total(quantity(r['scrap_qty']) for r in qs)
    prod = total(quantity(r['production_qty']) for r in ps)
    errors = []
    if known and total((qual,scrap)) > required: errors.append('合格与最终报废超过卡量')
    if production_known and prod > required: errors.append('生产登记超过卡量')
    return dict(qualified_qty=number(qual) if known else None, scrap_qty=number(scrap) if known else None,
                production_qty=number(prod) if production_known else None,
                coverage='full' if known else 'none', errors=errors)

def build_card_summary(catalog, plan_rows, actual_sources, unit=None, search=None, plan_source=None, include_revoked=False):
    from backend.capacity_contract import validate as validate_capacity
    from backend.plan_capacity import build_display
    capacities=validate_capacity((plan_source or {}).get('meta',{}),plan_rows)
    def indexed(source):
        result=dict(source);covers={};records={}
        for c in source.get('coverage',[]):
            if c['available']==1 and c['status'] in ('ok','refresh_failed'):
                ids=c.get('covered_card_op_ids')
                if ids is None:ids=json.loads(c['covered_card_op_ids_json'])
                covers.setdefault(c['channel'],set()).update(ids)
        for r in source.get('rows',[]):
            if not r.get('voided',False):records.setdefault((r.get('unit_code'),r['card_op_id']),[]).append(r)
        result.update(_coverage_index=covers,_record_index=records)
        return result
    actual_sources={u:indexed(s) for u,s in actual_sources.items()}
    if plan_source is not None:plan_source=indexed(dict(plan_source,rows=[]))
    plans_by_op={}
    for p in plan_rows:
        if p['source_kind']=='card':plans_by_op.setdefault(p['card_op_id'],[]).append(p)
    management_by_op={}
    for state in (plan_source or {}).get('operation_states',[]):
        # Validated packages have unique IDs; direct calls retain first-match semantics.
        if state['card_op_id'] not in management_by_op:
            management_by_op[state['card_op_id']]=state['management_state']
    rows = {}
    for card in catalog.get('cards', []):
        lifecycle_status=card.get('lifecycle',{}).get('status','active')
        if lifecycle_status!='active' and not include_revoked:continue
        required=quantity(card['quantity'])
        for op in card['operations']:
            if unit and op['unit_code'] != unit: continue
            key = (card['task_no'], card['material_code'], op['procedure_code'])
            row = rows.setdefault(key, dict(task_no=key[0], material_code=key[1], procedure_code=key[2],
                                           drawing_nos=[], material_names=[], names=[], unit_codes=[], sfc_details=[]))
            for field, value in (('drawing_nos',card['drawing_no']),('material_names',card['material_name']),
                                 ('names',op['name']),('unit_codes',op['unit_code'])):
                if value not in row[field]: row[field].append(value)
            identity = op['card_op_id']
            detail = dict(sfc=card['sfc'],card_op_id=identity,unit_code=op['unit_code'],seq=op['seq'],
                          procedure_code=op['procedure_code'],name=op['name'],drawing_no=card['drawing_no'],
                          required_qty=card['quantity'],source_lifecycle=lifecycle_status)
            source = actual_sources.get(op['unit_code'], dict(_coverage_index={},_record_index={}))
            detail.update(_actual_detail(source,op['unit_code'],identity,required))
            plans = plans_by_op.get(identity,[])
            detail['plan_items'] = plans
            if op['unit_code'] in ('CG','ZL'):
                detail.update(plan_state='not_applicable',planned_qty=None)
            elif op['unit_code'] in ('HGX','PQ'):
                detail.update(plan_state='not_connected',planned_qty=None)
            else:
                connected = _covered(plan_source, 'plan', identity) if plan_source is not None else bool(plans)
                management=management_by_op.get(identity,'current')
                detail['completed_plan_qty']=number(total(quantity(p['quantity']) for p in plans if p['state']=='completed'))
                detail['deleted_plan_qty']=number(total(quantity(p['quantity']) for p in plans if p['state']=='deleted'))
                assigned = total(quantity(p['quantity']) for p in plans if p['state']=='assigned')
                if assigned > required: detail['errors'].append('已安排计划超过卡量')
                detail.update(planned_qty=number(assigned) if connected else None,
                              plan_state=('assigned' if assigned==required else 'partial' if assigned>0 else
                                          'completed' if plans and all(p['state']=='completed' for p in plans) else
                                          'deleted' if plans and all(p['state']=='deleted' for p in plans) else
                                          management if not plans and management!='current' else
                                          'hold' if plans and all(p['state']=='hold' for p in plans) else 'pending') if connected else 'not_connected')
                if not connected and plan_source and plan_source.get('meta'):detail['plan_state']='not_imported'
            detail['actual_state'] = source.get('state','never_connected')
            row['sfc_details'].append(detail)
    result=[]
    for key in sorted(rows):
        row=rows[key];details=row['sfc_details']
        # Compute before API paging truncates sfc_details. Preserve existing group identity.
        current_plans=[p for d in details if d['unit_code']=='JJ' and d['source_lifecycle']=='active'
                       and management_by_op.get(d['card_op_id'],'current')=='current'
                       and (plan_source is None or _covered(plan_source,'plan',d['card_op_id']))
                       for p in d['plan_items']]
        row['plan_display']=build_display(current_plans,capacities)
        row['revoked_sfc_count']=len({d['sfc'] for d in details if d['source_lifecycle']=='revoked'})
        if search and search.casefold() not in ' '.join([row['task_no'],row['material_code']]+row['drawing_nos']+row['material_names']).casefold():
            continue
        required = total(quantity(d['required_qty']) for d in details)
        row['required_qty'] = number(required)
        known = [d for d in details if d['qualified_qty'] is not None]
        known_qual = total(quantity(d['qualified_qty']) for d in known)
        row.update(known_qualified_qty=number(known_qual),qualified_qty=number(known_qual) if len(known)==len(details) else None,
                   known_required_qty=number(total(quantity(d['required_qty']) for d in known)),
                   coverage='full' if len(known)==len(details) else 'partial' if known else 'none',
                   errors=[d['sfc']+': '+e for d in details for e in d['errors']])
        row['status'] = 'data_error' if row['errors'] else 'complete' if row['coverage']=='full' and known_qual==required else 'incomplete' if row['coverage']=='full' else 'unknown'
        for name in ('production_qty','scrap_qty'):
            values = [quantity(d[name]) for d in details if d[name] is not None]
            row[name] = number(total(values)) if len(values)==len(details) else None
            row['known_'+name] = number(total(values))
        applicable = [d for d in details if d['plan_state']!='not_applicable']
        planned = [d for d in applicable if d['planned_qty'] is not None]
        row['plan_required_qty'] = number(total(quantity(d['required_qty']) for d in applicable))
        row['known_planned_qty'] = number(total(quantity(d['planned_qty']) for d in planned))
        row['planned_qty'] = row['known_planned_qty'] if applicable and len(planned)==len(applicable) else None
        row['plan_state'] = ('not_applicable' if not applicable else
                             applicable[0]['plan_state'] if all(d['plan_state']==applicable[0]['plan_state'] for d in applicable) and applicable[0]['plan_state'] in ('not_imported','completed','deleted') else
                             'not_connected' if not planned else
                             'partial_coverage' if len(planned)!=len(applicable) else
                             'assigned' if row['planned_qty']==row['plan_required_qty'] else
                             'partial' if quantity(row['known_planned_qty'])>0 else
                             'hold' if all(d['plan_state']=='hold' for d in applicable) else 'pending')
        result.append(row)
    return result
