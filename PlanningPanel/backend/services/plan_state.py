"""Persistent plan state and quantity-conserving selected-item splits (Python 3.8)."""
import json
import math
import hashlib
import sqlite3
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4
from backend.database import get_db
from backend.runtime_config import get_config


def editable_item(db, identifier):
    row=db.execute('''SELECT o.*,COALESCE(o.quantity,t.quantity) AS plan_quantity
        FROM operations o JOIN tasks t ON t.id=o.task_id WHERE plan_item_id=?''',(identifier,)).fetchone()
    if row is None: raise ValueError('计划项不存在')
    guard_current(db, row)
    if row['frozen']: raise ValueError('计划项已冻结，请先解冻')
    return dict(row)


def record_event(db, identifier, action, before, after):
    return db.execute('''INSERT INTO plan_events(plan_item_id,action,before_json,after_json,recorded_at,actor)
        VALUES (?,?,?,?,?,?)''',(identifier,action,json.dumps(before,ensure_ascii=False,allow_nan=False),
        json.dumps(after,ensure_ascii=False,allow_nan=False),datetime.now(timezone(timedelta(hours=8))).isoformat(),
        get_config()['publisher_instance_id'])).lastrowid


class PlanActionError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode('utf8')).hexdigest()


def now():
    return datetime.now(timezone(timedelta(hours=8)))


def plan_capability():
    config = get_config()
    enabled = config.get('plan_v2_enabled') is True and config.get('dashboard_plan_v2_confirmed') is True
    if enabled:
        try:
            source=config['publisher_instance_id'];target=config['dashboard_plan_v2_target_instance_id'];approval=config['plan_v2_approval']
            if (str(UUID(source))!=source or str(UUID(target))!=target or config['plan_v2_source_instance_id']!=source or
                    not isinstance(approval,dict) or approval.get('feature')!='plan_v2' or
                    approval.get('source_instance_id')!=source or approval.get('target_instance_id')!=target or approval.get('units')!=['JJ']):
                raise ValueError('能力与实例未绑定')
            if any(not isinstance(approval.get(k),str) or not approval[k].strip() for k in ('confirmed_version','confirmed_by','confirmed_at','evidence')):
                raise ValueError('缺少部署确认记录')
            at=datetime.fromisoformat(approval['confirmed_at'])
            if at.tzinfo is None or at.utcoffset() is None:raise ValueError('确认时间缺少时区')
        except (ValueError,TypeError,KeyError,AttributeError):enabled=False
    return dict(enabled=enabled, message='' if enabled else '计划管理尚未启用：须先升级看板，绑定源与看板实例并保存版本/人员/时间/证据确认清单，再启用计划新版本')


def require_plan_capability():
    status = plan_capability()
    if not status['enabled']: raise PlanActionError('capability_required', status['message'])


def source_lifecycle(db, card_op_id):
    if not card_op_id: return None
    row = db.execute('''SELECT c.card_json FROM card_import_operations o
        JOIN card_import_cards c ON c.sfc=o.sfc WHERE o.card_op_id=?''', (card_op_id,)).fetchone()
    if row is None: raise ValueError('卡计划缺少来源登记，请核查')
    lifecycle = json.loads(row[0]).get('lifecycle', dict(status='active', revision=1, changed_at=None))
    if not isinstance(lifecycle, dict) or lifecycle.get('status') not in ('active', 'revoked'):
        raise ValueError('源卡状态无效，请核查')
    return lifecycle


def register_source_action_filter(db):
    # The bundled SQLite has no JSON1. Read the source register once inside the
    # caller's snapshot; the UDF avoids both all-leaf loading and IN bind limits.
    revoked=set()
    for sfc,raw in db.execute('SELECT sfc,card_json FROM card_import_cards'):
        state=json.loads(raw).get('lifecycle',{'status':'active'})
        if not isinstance(state,dict) or state.get('status') not in ('active','revoked'):
            raise ValueError('源卡状态无效，请核查')
        if state['status']=='revoked':revoked.add(sfc)
    db.create_function('r52_source_revoked',1,lambda sfc:int(sfc in revoked))


def guard_current(db, row, allow_frozen=False, allow_revoked=True):
    if row['lifecycle_state'] != 'current': raise PlanActionError('lifecycle_conflict','人工完工或已删除项须通过计划管理主动恢复')
    if not allow_frozen and row['frozen']: raise ValueError('计划项已冻结，请先解冻')
    lifecycle = source_lifecycle(db, row['card_op_id'])
    if not allow_revoked and lifecycle and lifecycle['status'] != 'active':
        raise PlanActionError('source_revoked','源卡已撤销，禁止新增安排；现有安排需人工处理')


def _target(db, kind, identifier):
    if kind == 'plan_item':
        row = db.execute('''SELECT o.*,t.task_no,t.drawing_no,t.part_name,t.deadline,
            COALESCE(o.quantity,t.quantity) AS plan_quantity FROM operations o
            JOIN tasks t ON t.id=o.task_id WHERE plan_item_id=?''', (identifier,)).fetchone()
        if row is None: raise PlanActionError('preview_conflict', '计划项已变化，请重新预览')
        result = dict(row)
        origin = db.execute("SELECT value FROM config WHERE key='plan_hours:'||?", (identifier,)).fetchone()
        result['hours_origin'] = origin[0] if origin else None
    else:
        row = db.execute('SELECT * FROM card_import_operations WHERE card_op_id=?', (identifier,)).fetchone()
        if row is None: raise PlanActionError('preview_conflict', '卡工序已变化，请重新预览')
        result = dict(row)
        children = [dict(r) for r in db.execute('SELECT * FROM operations WHERE card_op_id=? ORDER BY plan_item_id', (identifier,))]
        result['children'] = children
    op_id = result['card_op_id']
    if op_id:
        imported = db.execute('''SELECT o.*,c.card_json FROM card_import_operations o
            JOIN card_import_cards c ON c.sfc=o.sfc WHERE o.card_op_id=?''', (op_id,)).fetchone()
        card = json.loads(imported['card_json']); operation = json.loads(imported['operation_json'])
        result.update(task_no=card['task_no'],material_code=card['material_code'],drawing_no=card['drawing_no'],
            sfc=card['sfc'],procedure_code=operation['procedure_code'],op_content=operation['name'],
            source_kind='card',source_lifecycle=source_lifecycle(db,op_id),import_registration=dict(imported))
        if kind == 'card_op': result['plan_quantity'] = card['quantity']
    else:
        result.update(material_code=None,sfc=None,source_lifecycle=None)
    result.update(kind=kind,target_id=identifier)
    return result


def _group(target):
    return {key: target[key] for key in ('task_no','material_code','source_kind')}


def _group_members(db, group):
    if group['source_kind'] == 'legacy':
        return [dict(kind='plan_item',id=r[0]) for r in db.execute('''SELECT o.plan_item_id FROM operations o
            JOIN tasks t ON t.id=o.task_id WHERE source_kind='legacy' AND t.task_no=? ORDER BY o.plan_item_id''', (group['task_no'],))]
    members=[]
    for row in db.execute('''SELECT o.card_op_id FROM card_import_operations o JOIN card_import_cards c ON c.sfc=o.sfc
        WHERE c.task_no=? AND c.material_code=? ORDER BY o.card_op_id''',(group['task_no'],group['material_code'])):
        leaves=[r[0] for r in db.execute('SELECT plan_item_id FROM operations WHERE card_op_id=? ORDER BY plan_item_id',(row['card_op_id'],))]
        members.extend([dict(kind='plan_item',id=i) for i in leaves] if leaves else [dict(kind='card_op',id=row['card_op_id'])])
    return sorted(members,key=lambda x:(x['kind'],x['id']))


def _selection(value):
    def invalid(): raise PlanActionError('invalid_selection','请明确勾选稳定计划项及每个任务/零件来源组')
    if not isinstance(value,dict) or set(value)!= {'plan_item_ids','card_op_ids','scope','confirmed_groups'}: invalid()
    if value['scope'] not in ('explicit','whole_group'): invalid()
    for key in ('plan_item_ids','card_op_ids','confirmed_groups'):
        if not isinstance(value[key],list): invalid()
    if not value['plan_item_ids'] and not value['card_op_ids']: invalid()
    if sum(len(value[k]) for k in ('plan_item_ids','card_op_ids'))>10000: invalid()
    for key in ('plan_item_ids','card_op_ids'):
        ids=value[key]
        if any(not isinstance(i,str) for i in ids) or len(set(ids))!=len(ids): invalid()
        for i in ids:
            if key=='plan_item_ids':
                try:
                    if str(UUID(i))!=i: invalid()
                except (ValueError,TypeError): invalid()
            elif len(i)!=64 or any(c not in '0123456789abcdef' for c in i): invalid()
    groups=value['confirmed_groups']
    for g in groups:
        if not isinstance(g,dict) or set(g)!= {'task_no','material_code','source_kind'}: invalid()
        if not isinstance(g['task_no'],str) or g['source_kind'] not in ('card','legacy'): invalid()
        if g['source_kind']=='legacy':
            if g['material_code'] is not None: invalid()
        elif not isinstance(g['material_code'],str) or not g['material_code']: invalid()
    if len({canonical(g) for g in groups})!=len(groups): invalid()
    return dict(plan_item_ids=sorted(value['plan_item_ids']),card_op_ids=sorted(value['card_op_ids']),
        scope=value['scope'],confirmed_groups=sorted(groups,key=canonical))


def _observe(db, selection, validate=False):
    keys=[dict(kind='plan_item',id=i) for i in selection['plan_item_ids']]+[dict(kind='card_op',id=i) for i in selection['card_op_ids']]
    targets=[_target(db,k['kind'],k['id']) for k in sorted(keys,key=lambda k:(k['kind'],k['id']))]
    groups={canonical(g) for g in selection['confirmed_groups']}
    if validate:
        if {canonical(_group(t)) for t in targets}!=groups or any(t['kind']=='card_op' and t['children'] for t in targets):
            raise PlanActionError('invalid_selection','请逐任务确认来源组；有叶子工序须选择具体子项')
    members=[]
    if selection['scope']=='whole_group':
        for group in selection['confirmed_groups']:
            members.extend(_group_members(db,group))
        members=sorted(members,key=lambda x:(x['kind'],x['id']))
        if validate and members!=sorted(keys,key=lambda x:(x['kind'],x['id'])):
            raise PlanActionError('invalid_selection','整体操作必须明确勾选组内全部叶子及未生成工序')
    return dict(targets=targets,members=members)


def _transition(target, action):
    state=target['lifecycle_state'] if target['kind']=='plan_item' else target['management_state']
    if target.get('frozen'): return None,'frozen'
    next_state={'complete':'completed','delete':'deleted','restore':'current'}[action]
    if state==next_state: return None,'already_target'
    if (action=='complete' and state!='current') or (action=='restore' and state=='current'): return None,'invalid_transition'
    result=dict(target)
    if target['kind']=='plan_item':
        result.update(lifecycle_state=next_state,lifecycle_revision=target['lifecycle_revision']+1,
            machine_no=None,start_time=None,end_time=None,plan_status='active' if action=='restore' else target['plan_status'])
        if target['machine_no'] and target['start_time'] and target['end_time']:
            start=datetime.fromisoformat(target['start_time']);end=datetime.fromisoformat(target['end_time'])
            if end>start:
                result['last_plan_snapshot_json']=canonical({k:target[k] for k in ('machine_no','start_time','end_time')})
    else:
        result.update(management_state=next_state,management_revision=target['management_revision']+1)
    return result,None


def preview_plan_action(selection, action):
    require_plan_capability()
    if action not in ('complete','delete','restore'): raise PlanActionError('invalid_action','无效计划管理动作')
    selection=_selection(selection)
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        observed=_observe(db,selection,validate=True);eligible=[];skipped=[]
        for target in observed['targets']:
            after,reason=_transition(target,action)
            entry=dict(kind=target['kind'],id=target['target_id'],before=target,after=after)
            if reason: skipped.append(dict(entry,reason=reason))
            else: eligible.append(entry)
        created=now();identifier=str(uuid4())
        result=dict(preview_id=identifier,created_at=created.isoformat(),expires_at=(created+timedelta(minutes=30)).isoformat(),
            action=action,selection=selection,eligible=eligible,skipped=skipped,
            selection_fingerprint=fingerprint(dict(action=action,selection=selection)),observed_fingerprint=fingerprint(observed))
        db.execute('DELETE FROM plan_action_previews WHERE expires_at<? OR consumed_request_id IS NOT NULL',(created.isoformat(),))
        db.execute('INSERT INTO plan_action_previews VALUES (?,?,?,?,?,?)',
            (identifier,get_config()['publisher_instance_id'],result['expires_at'],canonical(result),None,created.isoformat()))
        return result


def apply_plan_action(preview_id, request_id):
    try:
        return _apply_plan_action(preview_id, request_id)
    except sqlite3.Error as exc:
        # The connection context has rolled back before exposing a typed failure.
        raise PlanActionError('persistence_failed', '计划保存失败，整次未保存，请重新预览') from exc


def _apply_plan_action(preview_id, request_id):
    try:
        if str(UUID(request_id))!=request_id or str(UUID(preview_id))!=preview_id: raise ValueError()
    except (ValueError,TypeError,AttributeError): raise PlanActionError('invalid_action','请求和预览身份须为UUID')
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        receipt=db.execute('SELECT * FROM plan_action_receipts WHERE request_id=?',(request_id,)).fetchone()
        if receipt:
            if receipt['preview_id']!=preview_id or receipt['owner']!=get_config()['publisher_instance_id']:
                raise PlanActionError('request_conflict','请求身份已绑定另一预览')
            return json.loads(receipt['result_json'])
        require_plan_capability()
        saved=db.execute('SELECT * FROM plan_action_previews WHERE preview_id=?',(preview_id,)).fetchone()
        if saved is None: raise PlanActionError('preview_consumed','预览已清理或已消费，请重新预览')
        if saved['owner']!=get_config()['publisher_instance_id']: raise PlanActionError('invalid_action','预览归属不符')
        if saved['consumed_request_id']: raise PlanActionError('preview_consumed','预览已被另一请求消费')
        if datetime.fromisoformat(saved['expires_at'])<=now(): raise PlanActionError('preview_expired','预览已过期，请重新预览')
        preview=json.loads(saved['preview_json'])
        observed=_observe(db,preview['selection'])
        if fingerprint(observed)!=preview['observed_fingerprint']: raise PlanActionError('preview_conflict','选择成员或计划字段已变化，整次未保存，请重新预览')
        if not preview['eligible']: raise PlanActionError('nothing_eligible','没有可处理项；冻结项须解冻后重新预览')
        audit=[];after=[];action=preview['action']
        for entry in preview['eligible']:
            before=entry['before'];updated=entry['after'];identifier=entry['id']
            if entry['kind']=='plan_item':
                db.execute('''UPDATE operations SET lifecycle_state=?,lifecycle_revision=?,last_plan_snapshot_json=?,
                    machine_no=NULL,start_time=NULL,end_time=NULL,plan_status=? WHERE plan_item_id=?''',
                    (updated['lifecycle_state'],updated['lifecycle_revision'],updated['last_plan_snapshot_json'],updated['plan_status'],identifier))
            else:
                db.execute('UPDATE card_import_operations SET management_state=?,management_revision=? WHERE card_op_id=?',
                    (updated['management_state'],updated['management_revision'],identifier))
            audit.append(record_event(db,identifier,action,before,updated));after.append(dict(kind=entry['kind'],id=identifier,
                state=updated.get('lifecycle_state',updated.get('management_state')),
                revision=updated.get('lifecycle_revision',updated.get('management_revision'))))
        if preview['selection']['scope']=='whole_group':
            ids={e['before']['card_op_id'] for e in preview['eligible'] if e['kind']=='plan_item' and e['before']['card_op_id']}
            for identifier in ids:
                states=[(r[0],r[1]) for r in db.execute('SELECT lifecycle_state,frozen FROM operations WHERE card_op_id=?',(identifier,))]
                desired={'complete':'completed','delete':'deleted','restore':'current'}[action]
                if states and all(state==desired and not frozen for state,frozen in states):
                    before=_target(db,'card_op',identifier)
                    if before['management_state']!=desired:
                        db.execute('UPDATE card_import_operations SET management_state=?,management_revision=management_revision+1 WHERE card_op_id=?',(desired,identifier))
                        audit.append(record_event(db,identifier,action,before,_target(db,'card_op',identifier)))
        result=dict(request_id=request_id,preview_id=preview_id,action=action,applied=[dict(kind=e['kind'],id=e['id']) for e in preview['eligible']],
            skipped=preview['skipped'],after=after,audit_refs=audit,local_state='saved',shared_state='pending')
        db.execute("INSERT OR REPLACE INTO config VALUES ('plan_lifecycle_publication_requested','1')")
        db.execute('UPDATE plan_action_previews SET consumed_request_id=? WHERE preview_id=?',(request_id,preview_id))
        db.execute('INSERT INTO plan_action_receipts VALUES (?,?,?,?,?,?,?)',
            (request_id,preview_id,saved['owner'],fingerprint(dict(action=action,preview_id=preview_id,selection_fingerprint=preview['selection_fingerprint'])),canonical(result),canonical(audit),now().isoformat()))
        return result


def change_plan_state(plan_item_id: str, action: str) -> dict:
    if action not in ('cancel_assignment','hold','restore'): raise ValueError('无效计划状态操作')
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        before=editable_item(db,plan_item_id)
        if before['plan_status']=='hold' and action!='restore':
            raise ValueError('暂不排产项必须人工恢复')
        if action=='restore' and before['plan_status']!='hold': raise ValueError('仅暂不排产项可恢复')
        status='hold' if action=='hold' else 'active'
        db.execute('''UPDATE operations SET plan_status=?,machine_no=NULL,start_time=NULL,end_time=NULL
            WHERE plan_item_id=?''',(status,plan_item_id))
        after=dict(db.execute('SELECT * FROM operations WHERE plan_item_id=?',(plan_item_id,)).fetchone())
        record_event(db,plan_item_id,action,before,after)
        return dict(ok=True,before=before,after=after)


def split_plan_item(plan_item_id: str, quantities) -> dict:
    if not isinstance(quantities,list) or not 2<=len(quantities)<=50: raise ValueError('拆分项数必须为2—50')
    parts=[]
    for value in quantities:
        if not isinstance(value,str): raise ValueError('拆分数量须为十进制字符串')
        try: qty=Decimal(value)
        except InvalidOperation: raise ValueError('无效拆分数量')
        if not qty.is_finite() or qty<=0 or qty!=qty.to_integral_value() or qty>9223372036854775807:
            raise ValueError('拆分仅支持正整数数量，不能截断')
        parts.append(int(qty))
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        before=editable_item(db,plan_item_id)
        if sum(parts)!=before['plan_quantity']: raise ValueError('拆分数量之和必须等于所选项数量')
        group=before['split_group'] or (db.execute('SELECT COALESCE(MAX(split_group),0)+1 FROM operations').fetchone()[0])
        origin=db.execute('SELECT value FROM config WHERE key=?',('plan_hours:'+plan_item_id,)).fetchone()
        db.execute('DELETE FROM operations WHERE plan_item_id=?',(plan_item_id,))
        created=[];distributed=0;extra=float(before['extra_time'] or 0)
        for i,qty in enumerate(parts):
            share=extra-distributed if i==len(parts)-1 else extra*qty/before['plan_quantity']
            distributed+=share
            total=float(before['prep_time'] or 0)+math.ceil(qty/(before['parts_per_fixture'] or 1))*(float(before['process_time'] or 0)+float(before['setup_time'] or 0))+share
            identifier=str(uuid4())
            cursor=db.execute('''INSERT INTO operations(task_id,op_no,op_content,prep_time,process_time,setup_time,
                extra_time,total_time,quantity,split_group,sort_order,parts_per_fixture,work_type,source_kind,
                card_op_id,plan_item_id,plan_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (before['task_id'],before['op_no'],before['op_content'],before['prep_time'],before['process_time'],
                before['setup_time'],share,total,qty,group,before['sort_order']+i,before['parts_per_fixture'],
                before['work_type'],before['source_kind'],before['card_op_id'],identifier,before['plan_status']))
            if origin: db.execute('INSERT INTO config(key,value) VALUES (?,?)',('plan_hours:'+identifier,origin[0]))
            created.append(dict(db.execute('SELECT * FROM operations WHERE id=?',(cursor.lastrowid,)).fetchone()))
        record_event(db,plan_item_id,'split',before,dict(children=created))
        return dict(original_deleted=True,created=created)


MERGE_HOURS_FIELDS=(('prep_time','准备时间'),('process_time','工序工时'),('setup_time','装夹工时'),
    ('parts_per_fixture','一板几件'),('work_type','加工类型'))


def merge_plan_items(plan_item_ids) -> dict:
    """Inverse of split: unscheduled leaves of one operation become one leaf; quantity and extra time conserve."""
    if not isinstance(plan_item_ids,list) or not 2<=len(plan_item_ids)<=50: raise ValueError('合并项数必须为2—50')
    if len(set(plan_item_ids))!=len(plan_item_ids): raise ValueError('合并项不能重复')
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        leaves=[]
        for identifier in plan_item_ids:
            row=editable_item(db,identifier)
            guard_current(db,row,allow_revoked=False)
            label='工序%s 数量%s'%(row['op_no'],row['plan_quantity'])
            if row['plan_status']=='hold': raise ValueError(label+'为暂不排产，请先恢复到待排产')
            if row['machine_no'] or row['start_time'] or row['end_time']: raise ValueError(label+'已排产，请先取消安排')
            origin=db.execute('SELECT value FROM config WHERE key=?',('plan_hours:'+identifier,)).fetchone()
            row['hours_origin']=origin[0] if origin else None
            leaves.append(row)
        first=leaves[0]
        same_source=(lambda r:r['card_op_id']==first['card_op_id']) if first['card_op_id'] else \
            (lambda r:r['card_op_id'] is None and r['task_id']==first['task_id'] and str(r['op_no'])==str(first['op_no'])
             and r['split_group'] is not None and r['split_group']==first['split_group'])
        if not all(same_source(r) for r in leaves): raise ValueError('只能合并由同一道工序拆分出的计划项')
        for row in leaves[1:]:
            for field,name in MERGE_HOURS_FIELDS:
                if row[field]!=first[field]:
                    raise ValueError('工序%s 拆分项%s不一致（%s 与 %s），请先用“修改计划工时”统一后再合并'%(first['op_no'],name,first[field],row[field]))
            if row['hours_origin']!=first['hours_origin']:
                raise ValueError('工序%s 拆分项的工时来源不一致，请先用“修改计划工时”统一后再合并'%first['op_no'])
        quantity=sum(r['plan_quantity'] for r in leaves)
        extra=sum(float(r['extra_time'] or 0) for r in leaves)
        total=float(first['prep_time'] or 0)+math.ceil(quantity/(first['parts_per_fixture'] or 1))*(float(first['process_time'] or 0)+float(first['setup_time'] or 0))+extra
        identifier=str(uuid4())
        for row in leaves: db.execute('DELETE FROM operations WHERE plan_item_id=?',(row['plan_item_id'],))
        cursor=db.execute('''INSERT INTO operations(task_id,op_no,op_content,prep_time,process_time,setup_time,
            extra_time,total_time,quantity,split_group,sort_order,parts_per_fixture,work_type,source_kind,
            card_op_id,plan_item_id,plan_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (first['task_id'],first['op_no'],first['op_content'],first['prep_time'],first['process_time'],
            first['setup_time'],extra,total,quantity,first['split_group'],min(r['sort_order'] for r in leaves),
            first['parts_per_fixture'],first['work_type'],first['source_kind'],first['card_op_id'],identifier,'active'))
        if first['hours_origin']: db.execute('INSERT INTO config(key,value) VALUES (?,?)',('plan_hours:'+identifier,first['hours_origin']))
        created=dict(db.execute('SELECT * FROM operations WHERE id=?',(cursor.lastrowid,)).fetchone())
        for row in leaves: record_event(db,row['plan_item_id'],'merge',row,dict(merged_into=created))
        return dict(merged=[r['plan_item_id'] for r in leaves],created=created)
