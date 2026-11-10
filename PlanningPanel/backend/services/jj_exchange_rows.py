# Ported from Dashboard/backend/exchange_rows.py SHA256 8eb3b7d386ce6eea33dcf65f2215122f4cb02f3622dadcfdfbdd0796ed628446
"""Strict V2 SQLite value/reference validation after the table allowlist check."""
import re
from datetime import datetime
from backend.protocol_time import parse_time
from uuid import UUID
from backend.services.jj_actuals import quantity
from backend.exchange_v1 import PublicationError

def uuid(value):
    if not isinstance(value,str) or str(UUID(value))!=value:raise ValueError('V2 UUID无效')

def time(value,nullable=False):
    if value is None and nullable:return
    if not isinstance(value,str):raise ValueError('V2时间缺失')
    stamp=parse_time(value)
    if stamp.tzinfo is None or stamp.utcoffset() is None:raise ValueError('V2时间缺时区')

def positive(value):
    if type(value) is not int or value<1:raise ValueError('V2修订/代次无效')

def validate_v2(data,kind,unit,manifest):
    meta=data['meta'];expected={'schema_version','unit_code','task_version'}|({'source_times'} if kind=='actual' else set())
    if kind=='plan':
        from backend.capacity_contract import KEY,validate
        validate(meta,data['rows'])
        if KEY in meta:expected.add(KEY)
        from backend.calendar_contract import KEY as CALENDAR_KEY
        if CALENDAR_KEY in meta:expected.add(CALENDAR_KEY)
    else:
        from backend.first_article_contract import KEY as FIRST_ARTICLE_KEY
        if FIRST_ARTICLE_KEY in meta:expected.add(FIRST_ARTICLE_KEY)
    if set(meta)!=expected:raise ValueError('V2元数据键不符')
    if set(meta)!=expected:raise ValueError('V2元数据键不符')
    version=meta['task_version']
    if version is not None:
        if not isinstance(version,dict) or set(version)!= {'publisher_instance_id','publication_id','generation','published_at'}:raise ValueError('V2任务版本结构无效')
        uuid(version['publisher_instance_id']);uuid(version['publication_id']);positive(version['generation']);time(version['published_at'])
    channels=('plan',) if kind=='plan' else ('direct',) if unit in ('CG','ZL') else ('production','quality')
    if {c['channel'] for c in data['coverage']}!=set(channels):raise ValueError('V2通道覆盖不完整')
    covered=set()
    for c in data['coverage']:
        if type(c['available']) is not int:raise ValueError('V2覆盖可用标志无效')
        for identifier in c['covered_card_op_ids']:
            if not re.fullmatch('[0-9a-f]{64}',identifier):raise ValueError('V2工序身份无效')
            covered.add(identifier)
        if c['available']:
            if c['status']!='ok':raise ValueError('V2成功包覆盖状态无效')
            uuid(c['last_success_publication_id']);time(c['last_success_at'])
        elif c['status']=='ok':raise ValueError('不可用覆盖不能标成功')
    if (covered or any(r['card_op_id'] is not None for r in data['rows'])) and version is None:raise ValueError('V2卡引用缺采用任务版本')
    for r in data['rows']:
        if r['card_op_id'] is not None:
            if not re.fullmatch('[0-9a-f]{64}',r['card_op_id']):raise ValueError('V2卡引用无效')
            uuid(r['task_publication_id']);positive(r['task_generation'])
            if r['task_generation']>version['generation'] or r['task_generation']==version['generation'] and r['task_publication_id']!=version['publication_id']:raise ValueError('V2行任务版本与采用版本不符')
    if kind=='plan':
        from backend.exchange_plan_validation import validate_v2_snapshot
        validate_v2_snapshot(dict(schema_version=2,items=data['rows'],covered=sorted(covered),operation_states=data['operation_states'],task_version=version))
        return
    times=meta['source_times']
    if not isinstance(times,dict) or set(times)!= {'report','qc'}:raise ValueError('V2两库快照时间不完整')
    for value in times.values():time(value)
    if any(manifest.get(k)!=v for k,v in dict(task_publication_id=version['publication_id'] if version else None,task_generation=version['generation'] if version else None,source_times=times).items()):raise PublicationError('invalid_reference','V2 manifest与PackageMeta引用不一致')
    states=data['channel_states']
    if len(states)!=len(channels) or {s['channel'] for s in states}!=set(channels):raise PublicationError('coverage_invalid','V2 ChannelState缺失/重复')
    for s in states:
        if s['unit_code']!=unit or type(s['enabled']) is not int or s['enabled'] not in (0,1):raise ValueError('V2 ChannelState值无效')
        time(s['changed_at'],True)
    for r in data['rows']:
        if type(r['voided']) is not int or type(r['revision']) is not int:raise ValueError('V2实际标志/修订无效')
        channel=r['channel'];prefix='qc:' if channel=='quality' else 'report:'
        if not r['record_id'].startswith(prefix):raise ValueError('V2实际UUID命名空间无效')
        uuid(r['record_id'][len(prefix):]);time(r['recorded_at'])
        if channel=='direct' and r['production_qty']!='0':raise ValueError('V2直接登记不得虚造生产通道')
