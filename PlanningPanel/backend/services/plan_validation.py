"""Strict producer/restore checks for the R5.2 V2 plan snapshot."""
import re
from datetime import datetime
from uuid import UUID
from backend.exchange_v1 import _card_quantity
from backend.protocol_time import protocol_time, parse_time


def _uuid(value):
    if not isinstance(value,str) or str(UUID(value))!=value:raise ValueError('计划UUID无效')


def _positive(value):
    if type(value) is not int or value<1:raise ValueError('计划修订/代次无效')


def _arrangement(row, fields, required=False):
    values=[row[k] for k in fields]
    if all(v is None for v in values) and not required:return
    if any(not isinstance(v,str) or not v for v in values):raise ValueError('计划安排字段不完整')
    start=protocol_time(values[2]);end=protocol_time(values[3])
    if parse_time(end)<=parse_time(start):raise ValueError('计划结束须晚于开始')


def validate_v2_snapshot(snapshot, legacy_instance=False):
    if snapshot['schema_version']!=2:raise ValueError('计划快照版本无效')
    seen=set();card_ids=set()
    for row in snapshot['items']:
        identifier=row['plan_item_id'];_uuid(identifier)
        if identifier in seen:raise ValueError('计划叶子ID重复')
        seen.add(identifier);_card_quantity(row['quantity']);_positive(row['lifecycle_revision'])
        state=row['state']
        if state not in ('pending','assigned','hold','completed','deleted'):raise ValueError('计划状态无效')
        if type(row['frozen']) is not int or row['frozen'] not in (0,1) or state in ('completed','deleted') and row['frozen']:raise ValueError('历史计划冻结组合无效')
        for key in ('work_type','hours_source'):
            if row[key] is not None and not isinstance(row[key],str):raise ValueError('计划文本字段无效')
        current=('machine_id','machine_name','start_at','end_at')
        if state!='assigned' and any(row[k] is not None for k in current):raise ValueError('非安排状态仍占用当前资源')
        _arrangement(row,current,state=='assigned')
        _arrangement(row,('last_planned_machine_id','last_planned_machine_name','last_planned_start_at','last_planned_end_at'))
        if row['source_kind']=='legacy':
            if any(row[k] is not None for k in ('card_op_id','task_publication_id','task_generation')):raise ValueError('旧任务关联字段无效')
        elif row['source_kind']=='card':
            if not isinstance(row['card_op_id'],str) or not re.fullmatch('[0-9a-f]{64}',row['card_op_id']):raise ValueError('卡工序关联无效')
            _uuid(row['task_publication_id']);_positive(row['task_generation']);card_ids.add(row['card_op_id'])
        else:raise ValueError('计划来源无效')
    covered=snapshot['covered'];states=snapshot['operation_states'];known=set()
    if not isinstance(covered,list) or not isinstance(states,list) or len(set(covered))!=len(covered):raise ValueError('计划工序覆盖无效')
    version=snapshot['task_version']
    if version is not None:
        if not isinstance(version,dict) or set(version)!= {'publisher_instance_id','publication_id','generation','published_at'}:raise ValueError('任务来源版本元数据无效')
        if legacy_instance:
            if not isinstance(version['publisher_instance_id'],str) or not version['publisher_instance_id']:raise ValueError('任务来源实例缺失')
        else:_uuid(version['publisher_instance_id'])
        _uuid(version['publication_id']);_positive(version['generation'])
        protocol_time(version['published_at'])  # Validate only; keep adopted version bytes intact.
    for row in states:
        identifier=row['card_op_id']
        if not isinstance(identifier,str) or not re.fullmatch('[0-9a-f]{64}',identifier) or identifier in known:raise ValueError('工序管理ID无效')
        known.add(identifier);_positive(row['revision']);_positive(row['task_generation']);_uuid(row['task_publication_id'])
        if row['management_state'] not in ('current','completed','deleted'):raise ValueError('工序管理状态无效')
        if not version or row['task_generation']>version['generation'] or row['task_generation']==version['generation'] and row['task_publication_id']!=version['publication_id']:raise ValueError('工序来源超出采用的任务版本')
    if known!=set(covered) or not card_ids.issubset(known):raise ValueError('工序管理覆盖不完整')
    source={row['card_op_id']:(row['task_publication_id'],row['task_generation']) for row in states}
    if any(row['source_kind']=='card' and source[row['card_op_id']]!=(row['task_publication_id'],row['task_generation']) for row in snapshot['items']):raise ValueError('计划叶子与工序来源不一致')
