"""Source-only V1/V2 six-package validation. Consumer V1 entry stays strict."""
import json,uuid
from exchange_v1 import _json_file,_read_publication_once,read_publication,validate_card_projection,PublicationError
from registry import validate_lifecycle

UNITS=('JJ','HGX','PQ','CG','ZL')


def card_projection(card,schema):
    result=validate_card_projection(card)
    if schema==2:result['lifecycle']=validate_lifecycle(card.get('lifecycle'))
    return result


def read_catalog_publication(root,pointer):
    def once():
        schema=_json_file(root,pointer).get('schema_version')
        if type(schema) is not int or schema not in (1,2):raise PublicationError('unsupported_version',pointer)
        result=read_publication(root,pointer) if schema==1 else _read_publication_once(root,pointer,2)
        if schema==1:return result
        index=result.get('pointer')
        if not index:raise ValueError('源目录必须完整六包')
        catalog=None;tasks={}
        for part in result['packages']:
            uuid.UUID(part['manifest']['publisher_instance_id'])
            if len(part['files'])!=1:raise ValueError('源包只能包含一个JSON')
            data=json.loads(next(iter(part['files'].values())))
            if type(data.get('schema_version')) is not int or data['schema_version']!=2:raise ValueError('源包schema不一致')
            if 'unit_code' not in data:
                if catalog is not None or set(data)!={'schema_version','cards'}:raise ValueError('源目录重复或字段无效')
                catalog=data
            else:
                unit=data['unit_code']
                if unit not in UNITS or unit in tasks or set(data)!={'schema_version','unit_code','task_publication_id','task_generation','cards'}:raise ValueError('源任务单位重复或字段无效')
                if data['task_publication_id']!=index['publication_id'] or type(data['task_generation']) is not int or data['task_generation']!=index['generation']:raise ValueError('源任务版本不一致')
                tasks[unit]=data
        if catalog is None or set(tasks)!=set(UNITS) or not isinstance(catalog.get('cards'),list):raise ValueError('源六包角色不完整')
        cards=[card_projection(c,2) for c in catalog['cards']]
        if len({c['sfc'] for c in cards})!=len(cards):raise ValueError('源目录SFC重复')
        for unit in UNITS:
            expected=[dict(sfc=c['sfc'],card_op_ids=[o['card_op_id'] for o in c['operations'] if o['unit_code']==unit]) for c in cards if any(o['unit_code']==unit for o in c['operations'])]
            if tasks[unit]['cards']!=expected:raise ValueError('源任务关联漏项、错单位或顺序不一致')
        return result
    try:return once()
    except (ValueError,OSError):
        if pointer!='current.json':raise
        return once()
