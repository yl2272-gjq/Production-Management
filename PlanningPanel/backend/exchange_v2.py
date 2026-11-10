"""Opt-in V1/V2 consumer; the legacy V1 entry continues to reject schema2."""
from datetime import datetime,timezone,timedelta
from uuid import UUID
from backend.protocol_time import parse_time
from backend.exchange_v1 import _json_file,_read_publication_once,PublicationError,validate_card_projection

INITIAL=dict(status='active',revision=1,changed_at=None)

def lifecycle(value):
    if not isinstance(value,dict) or set(value)!={'status','revision','changed_at'}:raise PublicationError('invalid_field','源卡生命周期字段不完整')
    status,rev,at=value['status'],value['revision'],value['changed_at']
    if type(rev) is not int or rev<1:raise PublicationError('invalid_field','源卡生命周期修订无效')
    if rev==1:
        if status!='active' or at is not None:raise PublicationError('lifecycle_conflict','初始生命周期必须active/rev1/null')
    else:
        if status!='revoked' or not isinstance(at,str):raise PublicationError('lifecycle_conflict','撤销生命周期无效')
        at=parse_time(at).isoformat()  # Keep the persisted comparison projection stable; never rewrite packages.
    return dict(status=status,revision=rev,changed_at=at)

def compare_lifecycle(old,new):
    old=lifecycle(old);new=lifecycle(new)
    if new['revision']<old['revision']:
        raise PublicationError('lifecycle_rollback','源卡修订倒退或同修订状态/时间冲突')
    if new['revision']==old['revision'] and new!=old:
        raise PublicationError('lifecycle_conflict','源卡修订倒退或同修订状态/时间冲突')

def card_projection(card,schema):
    result=validate_card_projection(card)
    result['lifecycle']=lifecycle(card.get('lifecycle')) if schema==2 else dict(INITIAL)
    return result

def read_publication(root,pointer):
    def read():
        index=_json_file(root,pointer);schema=index.get('schema_version') if isinstance(index,dict) else None
        if type(schema) is not int or schema not in (1,2):raise PublicationError('unsupported_version',pointer)
        if schema==2:
            names=index.get('packages',[index.get('manifest')])
            if isinstance(names,list):
                for name in names:
                    manifest=_json_file(root,name)
                    if isinstance(manifest,dict) and manifest.get('schema_version')!=schema:
                        raise PublicationError('invalid_schema','六包或指针/manifest schema不一致')
        package=_read_publication_once(root,pointer,schema)
        if schema==2:
            parts=package.get('packages',[package])
            for p in parts:
                m=p['manifest']
                if str(UUID(m['publisher_instance_id']))!=m['publisher_instance_id']:raise ValueError('来源实例UUID无效')
                if m['schema_version']!=schema:raise ValueError('六包schema不一致')
        return package
    try:return read()
    except PublicationError:
        if pointer!='current.json' and not pointer.endswith('/current.json'):raise
        return read()
