"""Audited local-authority recovery. Shared data is evidence, never a restore source."""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from backend import database
from backend.runtime_config import get_config, require_isolated_path
from backend.services import plan_publication as pp
from backend.services.plan_state import fingerprint, now
from backend.protocol_time import protocol_time
from backend.capacity_contract import KEY as CAPACITY_KEY, validate as validate_capacity
from backend.calendar_contract import KEY as CALENDAR_KEY, validate as validate_calendar

_SECRET = os.urandom(32)
MEMORY = 'plan_recovery_memory'
SOURCE_MEMORY = 'card_recovery_control'
RECEIPT = 'plan_recovery_receipt:'
REVIEW = 'plan_recovery_review'
TERMINAL = ('completed', 'deleted')


def setting(db, key, default=None):
    row = db.execute('SELECT value FROM config WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def memory_merge(memory, snapshot, generation, instance):
    result = json.loads(pp.dumps(memory or dict(instance=instance, generation=0, leaves={}, operations={})))
    if result['instance'] != instance:
        raise ValueError('计划控制记录来源不符，请恢复原实例配置')
    result['generation'] = max(result['generation'], generation)
    result['schema_version'] = max(result.get('schema_version', 1), snapshot.get('schema_version', 1))
    for collection, rows, key, revision, state in (
            ('leaves', snapshot.get('items', []), 'plan_item_id', 'lifecycle_revision', 'state'),
            ('operations', snapshot.get('operation_states', []), 'card_op_id', 'revision', 'management_state')):
        for row in rows:
            item = dict(row)
            item[revision] = item.get(revision, 1)
            old = result[collection].get(item[key])
            if old and old[revision] == item[revision]:
                category = lambda r: r[state] if r[state] in TERMINAL else 'current'
                if category(old) != category(item):
                    raise ValueError('历史计划同修订状态冲突，请核查权威备份')
            if not old or item[revision] >= old[revision]:
                result[collection][item[key]] = item
    return result


def preserve_on_restore(live, candidate):
    """Called while activation then business lock are held, before atomic activation."""
    memory = setting(live, MEMORY)
    state = pp._state(live)
    if state.get('publisher_instance_id'):
        memory = memory_merge(memory, state.get('snapshot', {}) if state.get('shared_state') == 'published' else {},
                              state.get('generation', 0), state['publisher_instance_id'])
    high = setting(live, 'plan_schema_high_water', 1)
    if memory:
        memory['schema_version'] = max(memory.get('schema_version', 1), high)
    # Locally committed lifecycle facts are authority even before their next publication.
    cursor=live.cursor();cursor.row_factory=sqlite3.Row
    leaf_columns={r[1] for r in live.execute('PRAGMA table_info(operations)')}
    management_columns={r[1] for r in live.execute('PRAGMA table_info(card_import_operations)')}
    known=[dict(plan_item_id=r['plan_item_id'],card_op_id=r['card_op_id'],source_kind=r['source_kind'],
                state=r['lifecycle_state'],lifecycle_revision=r['lifecycle_revision'])
           for r in (cursor.execute('SELECT * FROM operations') if 'lifecycle_revision' in leaf_columns else []) if r['lifecycle_state'] in TERMINAL or r['lifecycle_revision']>1]
    operations=[dict(card_op_id=r['card_op_id'],management_state=r['management_state'],revision=r['management_revision'])
                for r in (cursor.execute('SELECT * FROM card_import_operations') if 'management_revision' in management_columns else []) if r['management_state'] in TERMINAL or r['management_revision']>1]
    if known or operations:
        memory=memory_merge(memory,dict(items=known,operation_states=operations),state.get('generation',0),get_config()['publisher_instance_id'])
    old = setting(candidate, MEMORY)
    if memory:
        merged = memory_merge(old, dict(items=list(memory['leaves'].values()),
                              operation_states=list(memory['operations'].values()), schema_version=memory.get('schema_version', 1)), memory['generation'], memory['instance'])
        candidate.execute('INSERT OR REPLACE INTO config VALUES (?,?)', (MEMORY, pp.dumps(merged)))
    # Preserve control evidence separately; do not restore business cards from a newer source.
    from backend.services.card_import import _source, check_source_control
    controls=[setting(candidate,SOURCE_MEMORY),_source(candidate),setting(live,SOURCE_MEMORY),_source(live)]
    controls=[s for s in controls if s and s.get('version')]
    if controls:
        from backend.services.catalog_baseline_migration import proven_restore_controls
        controls=proven_restore_controls(controls,[setting(candidate,'catalog_baseline_migration:JJ'),setting(live,'catalog_baseline_migration:JJ')])
        chosen=max(controls,key=lambda s:s['version']['generation'])
        for old in controls:check_source_control(chosen,old)
        candidate.execute('INSERT OR REPLACE INTO config VALUES (?,?)',(SOURCE_MEMORY,pp.dumps(chosen)))


def read_snapshot(package):
    """Validate exchange shape and semantics before trusting historical revision floors."""
    m = package['manifest']; schema = m['schema_version']
    if m['publisher'] != 'PlanningPanel' or m.get('unit_code', 'JJ') != 'JJ' or len(package['files']) != 1:
        raise ValueError('计划发布者/单位/文件数不符')
    name, raw = next(iter(package['files'].items()))
    if not name.startswith('计划/JJ/versions/') or not name.endswith('.db'):
        raise ValueError('计划交换文件角色不符')
    path = Path(require_isolated_path(get_config()['output_dir'], get_config())) / ('.recovery-check-' + uuid4().hex + '.db')
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_bytes(raw)
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as con:
            con.row_factory = sqlite3.Row
            if con.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('计划交换库完整性校验失败')
            # Compare against the producer's frozen exchange schema, including columns.
            with closing(sqlite3.connect(':memory:')) as shape:
                shape.executescript(pp.DDL_V2 if schema == 2 else pp.DDL)
                tables = {r[0] for r in shape.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")} != tables:
                    raise ValueError('计划交换白名单表不符')
                for table in tables:
                    if {r[1] for r in con.execute('PRAGMA table_info('+table+')')} != {r[1] for r in shape.execute('PRAGMA table_info('+table+')')}:
                        raise ValueError('计划交换字段不符')
            meta = {r[0]: json.loads(r[1]) for r in con.execute('SELECT * FROM PackageMeta')}
            coverage = [dict(r) for r in con.execute('SELECT * FROM Coverage')]
            if (set(meta)-{CAPACITY_KEY,CALENDAR_KEY} != {'schema_version', 'unit_code', 'task_version'}
                    or meta['schema_version'] != schema or meta['unit_code'] != 'JJ' or len(coverage) != 1):
                raise ValueError('计划元数据/覆盖不符')
            c = coverage[0]
            if (c['source_kind'], c['unit_code'], c['channel'], c['status'], c['available'], c['last_success_publication_id'], c['last_success_at']) != ('plan', 'JJ', 'plan', 'ok', 1, m['publication_id'], m['published_at']):
                raise ValueError('计划覆盖版本证据不符')
            snapshot = dict(items=[dict(r) for r in con.execute('SELECT * FROM PlanRow ORDER BY plan_item_id')],
                            covered=json.loads(c['covered_card_op_ids_json']), task_version=meta['task_version'])
            validate_capacity(meta,snapshot['items'])
            if CAPACITY_KEY in meta:snapshot[CAPACITY_KEY]=meta[CAPACITY_KEY]
            validate_calendar(meta)
            if CALENDAR_KEY in meta:snapshot[CALENDAR_KEY]=meta[CALENDAR_KEY]
            if schema == 2:
                snapshot.update(schema_version=2, operation_states=[dict(r) for r in con.execute('SELECT * FROM PlanOperationState ORDER BY card_op_id')])
                from backend.services.plan_validation import validate_v2_snapshot
                validate_v2_snapshot(snapshot)
            else:
                # Adapt V1 only for validation/control comparison; never publish invented history.
                if any(row['state'] not in ('pending','assigned','hold') for row in snapshot['items']):
                    raise ValueError('V1计划含不支持的状态')
                adapted=json.loads(pp.dumps(snapshot));adapted['schema_version']=2
                for row in adapted['items']:
                    row.update(lifecycle_revision=1, **{k:None for k in ('last_planned_machine_id','last_planned_machine_name','last_planned_start_at','last_planned_end_at')})
                v=adapted['task_version']
                refs={r['card_op_id']:r for r in adapted['items'] if r['source_kind']=='card'}
                adapted['operation_states']=[dict(card_op_id=i,management_state='current',revision=1,
                    task_publication_id=refs[i]['task_publication_id'] if i in refs else v['publication_id'],
                    task_generation=refs[i]['task_generation'] if i in refs else v['generation']) for i in adapted['covered']]
                from backend.services.plan_validation import validate_v2_snapshot
                validate_v2_snapshot(adapted, legacy_instance=True)
                # Return the original V1 projection: no invented management/history facts.
            return snapshot
    finally:
        if path.exists():path.unlink()


def shared_evidence(root, state, memory):
    from backend.exchange_v1 import _manifest, _json_file, _safe_file
    try:
        with os.scandir(str(root)):pass
    except OSError as exc:
        raise ValueError('共享目录不可达，请检查共享连接、路径和访问权限，恢复连接后重新预览；诊断：'+str(exc)) from exc
    pointer = Path(_safe_file(str(root), pp.POINTER))
    raw = pointer.read_bytes() if pointer.exists() else None
    packages = []
    if raw is not None:packages.append(pp.read_plan_publication(str(root)))
    folder = root/'计划/JJ/versions'
    if folder.exists():
        for path in sorted(folder.glob('*.manifest.json')):
            relative = path.relative_to(root).as_posix()
            schema = _json_file(str(root), relative).get('schema_version')
            if type(schema) is not int or schema not in (1,2):raise ValueError('历史计划版本不支持')
            manifest, files = _manifest(str(root), relative, schema)
            packages.append(dict(manifest=manifest, files=files))
    if not packages:raise ValueError('共享计划及历史证据缺失；请恢复可信完整交换备份后重新核查')
    versions={}; snapshots={}; evidence={}
    instance=get_config()['publisher_instance_id']
    for package in sorted(packages,key=lambda p:p['manifest']['generation']):
        m=package['manifest'];g=m['generation']
        if m['publisher_instance_id']!=instance:raise ValueError('共享/历史计划来源不同，禁止接管')
        if m['schema_version']>2:raise ValueError('共享计划版本不支持')
        digest=fingerprint(m)
        if g in versions and versions[g]!=digest:raise ValueError('历史计划同代次冲突')
        versions[g]=digest;evidence[str(g)]=m
        snapshot=read_snapshot(package);snapshots[g]=snapshot
        memory=memory_merge(memory,snapshot,g,instance)
    high=max(memory['generation'],state.get('generation',0))
    return dict(pointer_hash=hashlib.sha256(raw).hexdigest() if raw else None, manifests=evidence,
                high=high, latest=snapshots[max(snapshots)], version=evidence[str(max(snapshots))], memory=memory)


def observe():
    runtime=get_config();root=Path(require_isolated_path(runtime['share_root'],runtime))
    with database.read_db() as con:
        con.execute('BEGIN');captured=pp._capture(con);revision=pp._revision(con)
        state=pp._state(con);memory=setting(con,MEMORY)
        schema_high=setting(con,'plan_schema_high_water',1)
        local_cards=[json.loads(r[0]) for r in con.execute('SELECT card_json FROM card_import_cards ORDER BY sfc')]
        legacy_labels={r['plan_item_id']:dict(task_no=r['task_no'],drawing_no=r['drawing_no'],sfc='',name=r['op_content'])
            for r in con.execute("SELECT o.plan_item_id,o.op_content,t.task_no,t.drawing_no FROM operations o JOIN tasks t ON t.id=o.task_id WHERE o.source_kind='legacy'")}
        from backend.services.card_import import _source
        source=_source(con)
        source_control=setting(con,SOURCE_MEMORY)
    if state.get('publisher_instance_id') not in (None,runtime['publisher_instance_id']):
        raise ValueError('本地发布来源与配置不同，请恢复原实例配置')
    snapshot=pp._snapshot(captured);shared=shared_evidence(root,state,memory)
    if snapshot.get('schema_version',1)==1 and max(schema_high,shared['memory'].get('schema_version',1))>1:
        raise ValueError('已验证计划曾采用V2，禁止降级；请恢复原V2部署确认配置，核查看板升级后重新预览')
    blockers=[];card_evidence=None;labels=legacy_labels
    if source.get('version') or local_cards or source_control:
        from backend.services.card_import import _read_cards,_catalog_baseline
        from backend.exchange_v1 import immutable_card_projection,card_assignment_evidence
        from backend.exchange_v2 import lifecycle,INITIAL
        cards,version,checksums,schema=_read_cards(str(root))
        old=source.get('version')
        if not old or version['publisher_instance_id']!=old['publisher_instance_id'] or version['generation']<old['generation'] or schema<source.get('schema_version',1):
            raise ValueError('流程卡来源/版本不符，禁止重新发布')
        if version['generation']==old['generation'] and version!=old:raise ValueError('流程卡同代次版本冲突')
        baseline=_catalog_baseline(source,cards,version,checksums)
        from backend.services.card_import import check_source_control
        check_source_control(dict(version=version,checksums=checksums,schema_version=schema,catalog_baseline=baseline),source_control)
        incoming={c['sfc']:c for c in cards}
        for c in cards:
            for op in c['operations']:
                labels[op['card_op_id']]=dict(sfc=c['sfc'],task_no=c['task_no'],drawing_no=c['drawing_no'],name=op['name'])
        for local in local_cards:
            card=incoming.get(local['sfc'])
            if card is None or immutable_card_projection(local)!=immutable_card_projection(card) or card_assignment_evidence(local)!=card_assignment_evidence(card):
                raise ValueError('流程卡不可变内容/分配不符，请核查权威备份')
            if lifecycle(local.get('lifecycle',INITIAL))!=lifecycle(card.get('lifecycle',INITIAL)):
                blockers.append(dict(kind='source',id=local['sfc'],resolution='先在流程卡任务区手动采集最新六包，核查源卡已撤销及现有安排待处理清单，再重新预览'))
        card_evidence=dict(version=version,checksums=checksums,schema=schema)
    local={r['plan_item_id']:r for r in snapshot['items']}
    latest={r['plan_item_id']:r for r in shared['latest']['items']}
    local_capacity={r['plan_item_id']:r for r in snapshot.get(CAPACITY_KEY,{}).get('items',[])}
    shared_capacity={r['plan_item_id']:r for r in shared['latest'].get(CAPACITY_KEY,{}).get('items',[])}
    blockers.extend(terminal_blockers(snapshot,captured[4],shared['memory']))
    binding=dict(revision=revision,snapshot=snapshot,cards=local_cards,source=source,source_control=source_control,state=state,
                 config=runtime,card_evidence=card_evidence,shared={k:v for k,v in shared.items() if k not in ('latest','memory')},memory=memory)
    preview=dict(local_source=runtime['publisher_instance_id'],local_version=state.get('generation',0),
        local_revision=revision,shared_source=shared['version']['publisher_instance_id'],shared_version=shared['version'],
        local=snapshot,shared=shared['latest'],local_only=[r for i,r in local.items() if i not in latest],
        shared_only=[r for i,r in latest.items() if i not in local],
        changed=[dict(local=r,shared=latest[i]) for i,r in local.items() if i in latest and r!=latest[i]],
        capacity_changed=[dict(plan_item_id=i,local=local_capacity.get(i),shared=shared_capacity.get(i))
                          for i in sorted(local.keys() & latest.keys()) if local_capacity.get(i)!=shared_capacity.get(i)],
        blockers=blockers,labels=labels,can_confirm=not blockers,next_generation=shared['high']+1,
        warning='以本地权威计划重新发布；共享独有计划、拆分、设备与时间变更可能丢失。共享记录仅用于核查，不补建计划、回执或旧审计。')
    return preview,binding,shared


def terminal_blockers(snapshot,operations,memory):
    blockers=[];local={r['plan_item_id']:r for r in snapshot['items']}
    for identifier,old in (memory or {}).get('leaves',{}).items():
        if old['state'] not in TERMINAL:continue
        targets=[local[identifier]] if identifier in local else [r for r in local.values() if
            r['source_kind']==old['source_kind'] and (old['source_kind']=='legacy' or r['card_op_id']==old['card_op_id'])]
        safe=('deleted',) if old['state']=='deleted' else TERMINAL
        if any(r['state'] not in safe for r in targets):
            blockers.append(dict(kind='leaf',id=identifier,card_op_id=old['card_op_id'],state=old['state'],
                resolution='在计划管理核对同工序全部本地叶子，显式人工完工/删除（共享已删除须删除）；缺少拆分对应时保守处理整个工序。旧任务无法对应时核查全部旧计划或找回权威备份。不会从共享重造缺失叶子'))
    for row in operations:
        old=(memory or {}).get('operations',{}).get(row['card_op_id'])
        # Leaves own lifecycle; the management row governs only unborn operations.
        if old and old['management_state'] in TERMINAL and not any(r['card_op_id']==row['card_op_id'] for r in snapshot['items']):
            safe=('deleted',) if old['management_state']=='deleted' else TERMINAL
            if row['management_state'] not in safe:
                blockers.append(dict(kind='operation',id=row['card_op_id'],state=old['management_state'],
                    resolution='在计划管理选择该未生成工序，显式人工完工/删除；共享已删除须删除，然后重新预览'))
    return blockers


def review_status(db):
    """A persisted preview pauses automatic publication until its token deadline.

    Expiry is evaluated on every observation, including after process restart;
    stale records are inert and are replaced by the next preview/cancel.
    """
    saved=setting(db,REVIEW)
    active=bool(saved and saved['expires']>time.time())
    return dict(active=active,expires_at=saved['expires'] if active else None)


def active_review(db):
    return review_status(db)['active']


def clear_review(db, preview_id):
    """A successful confirmed publication releases only its own preview pause."""
    saved=setting(db,REVIEW)
    if saved and saved['id']==preview_id:
        db.execute('DELETE FROM config WHERE key=?',(REVIEW,))



def preview():
    # The same mutex orders successful previews against automatic publication.
    with pp._publication_lock():
        result,binding,_=observe()
        value=dict(id=str(uuid4()),expires=time.time()+1800)
        with database.get_db() as con:
            con.execute('BEGIN IMMEDIATE')
            if pp._revision(con)!=binding['revision']:
                raise ValueError('本地已变化，请重新预览')
            con.execute('INSERT OR REPLACE INTO config VALUES (?,?)',(REVIEW,pp.dumps(value)))
            # The local pause is a config write, so bind the resulting revision,
            # not the observation made immediately before that write.
            binding['revision']=pp._revision(con)
            result['local_revision']=binding['revision']
        payload=pp.dumps(dict(value,binding=fingerprint(binding)))
        token=base64.urlsafe_b64encode(payload.encode()).decode()+'.'+hmac.new(_SECRET,payload.encode(),hashlib.sha256).hexdigest()
        return dict(result,token=token,expires_at=value['expires'])


def _review_identity(token):
    try:
        encoded,signature=token.split('.')
        value=json.loads(base64.urlsafe_b64decode(encoded).decode())
        if str(UUID(value['id']))!=value['id'] or not isinstance(value['expires'],(int,float)):
            raise ValueError()
        return value
    except (ValueError,TypeError,AttributeError,KeyError):
        raise ValueError('核查取消身份无效，请重新读取发布状态')


def cancel(token):
    """Cancel only the preview represented by this bearer, including after restart.

    A random persisted preview id is the cancellation credential. Confirmation
    still requires the process HMAC and complete binding; cancellation cannot
    publish or clear a newer preview owned by another token.
    """
    value=_review_identity(token)
    with pp._publication_lock(),database.get_db() as con:
        con.execute('BEGIN IMMEDIATE')
        saved=setting(con,REVIEW)
        matched=bool(saved and hmac.compare_digest(saved['id'],value['id']) and saved['expires']==value['expires'])
        if matched:con.execute('DELETE FROM config WHERE key=?',(REVIEW,))
    return dict(cancelled=matched)


def _token(token):
    try:
        encoded,signature=token.split('.');raw=base64.urlsafe_b64decode(encoded).decode()
        if not hmac.compare_digest(signature,hmac.new(_SECRET,raw.encode(),hashlib.sha256).hexdigest()):raise ValueError()
        value=json.loads(raw)
        if value['expires']<=time.time():raise ValueError()
        return value
    except (ValueError,TypeError,AttributeError,KeyError):raise ValueError('预览已过期或服务已重启，请重新预览')


def validate_pending(state):
    recovery=state.get('recovery')
    if not recovery:return
    runtime=get_config()
    if fingerprint(runtime)!=recovery['config_hash']:raise ValueError('恢复发布配置已变化，请重新预览')
    with database.read_db() as con:
        captured=pp._capture(con)
    if captured[3]!=state['input_revision'] or pp._snapshot(captured)!=state['snapshot']:
        raise ValueError('恢复确认后本地计划已变化，请重新预览')
    shared=shared_evidence(Path(runtime['share_root']),state,None)
    # A failed attempt may have left its own immutable files; they are already reserved.
    manifests={k:v for k,v in shared['manifests'].items() if v['publication_id']!=state['publication_id']}
    if manifests!=recovery['shared_manifests']:raise ValueError('恢复确认后共享历史已变化，请重新预览')
    pointer_hash=shared['pointer_hash']
    if pointer_hash!=recovery['pointer_hash']:
        current=pp.read_plan_publication(runtime['share_root'])['manifest']
        if current['publication_id']!=state['publication_id']:raise ValueError('恢复确认后共享指针已变化，请重新预览')
    if recovery['card_evidence']:
        from backend.services.card_import import _read_cards
        _,v,c,s=_read_cards(runtime['share_root'])
        if dict(version=v,checksums=c,schema=s)!=recovery['card_evidence']:raise ValueError('恢复确认后流程卡版本已变化，请重新预览')


def confirm(token,request_id,actor,reason,acknowledged):
    try:
        valid=isinstance(request_id,str) and str(UUID(request_id))==request_id
    except (ValueError,TypeError,AttributeError):
        valid=False
    if not valid:raise ValueError('请求身份须为UUID')
    if acknowledged is not True or not isinstance(actor,str) or not actor.strip() or not isinstance(reason,str) or not reason.strip():
        raise ValueError('须填写核查人、原因并明确确认差异与缺失范围')
    if len(actor)>100 or len(reason)>2000:raise ValueError('核查人或原因过长')
    request_hash=fingerprint(dict(token=token,actor=actor,reason=reason,acknowledged=acknowledged))
    with pp._publication_lock(),database.activation_lock():
        with database.read_db() as con:receipt=setting(con,RECEIPT+request_id)
        if receipt:
            if receipt['request_hash']!=request_hash:raise ValueError('同一请求身份已绑定不同确认')
            return receipt['result']
        value=_token(token)
        with database.read_db() as con:
            if setting(con,'plan_recovery_consumed:'+value['id']):raise ValueError('预览已确认，请核查原请求或重新预览')
            review=setting(con,REVIEW)
            if not review or review['id']!=value['id'] or not active_review(con):
                raise ValueError('预览已取消、过期或已被替换，请重新预览')
        result,binding,shared=observe()
        if fingerprint(binding)!=value['binding']:raise ValueError('本地修订、恢复时点或共享版本已变化，请重新预览')
        if result['blockers']:raise ValueError('存在未处理的终态/源撤销，请按预览处理后重新预览')
        from backend.services.migrations import backup_database
        safety=Path(require_isolated_path(get_config()['backup_dir'],get_config()))/('scheduler_restore_backup_republish_'+uuid4().hex+'.db')
        with database.DATABASE_LOCK:
            with database.read_db() as con:
                if pp._revision(con)!=binding['revision']:raise ValueError('本地已变化，请重新预览')
            backup_database(database.DB_PATH,safety)
            with database.get_db() as con:
                con.execute('BEGIN IMMEDIATE')
                if pp._revision(con)!=binding['revision']:raise ValueError('本地已变化，请重新预览')
                before=pp._snapshot(pp._capture(con))
                for row in before['items']:
                    old=shared['memory']['leaves'].get(row['plan_item_id'])
                    if old and 'lifecycle_revision' in row:
                        category=lambda r:r['state'] if r['state'] in TERMINAL else 'current'
                        revision=max(row['lifecycle_revision'],old['lifecycle_revision']+int(category(row)!=category(old)))
                        if revision!=row['lifecycle_revision']:con.execute('UPDATE operations SET lifecycle_revision=? WHERE plan_item_id=?',(revision,row['plan_item_id']))
                for row in before.get('operation_states',[]):
                    old=shared['memory']['operations'].get(row['card_op_id'])
                    if old:
                        revision=max(row['revision'],old['revision']+int(row['management_state']!=old['management_state']))
                        if revision!=row['revision']:con.execute('UPDATE card_import_operations SET management_revision=? WHERE card_op_id=?',(revision,row['card_op_id']))
                after=pp._snapshot(pp._capture(con));stamp=protocol_time(now().isoformat())
                audit=con.execute('INSERT INTO plan_events(plan_item_id,action,before_json,after_json,recorded_at,actor) VALUES (?,?,?,?,?,?)',
                    (request_id,'recovery_republish',pp.dumps(dict(preview=result,binding_hash=value['binding'])),
                     pp.dumps(dict(snapshot=after,reason=reason,confirmed=True,preview_id=value['id'],safety_backup=str(safety))),stamp,actor)).lastrowid
                recovery=dict(request_id=request_id,audit_ref=audit,safety_backup=str(safety),review_id=value['id'],
                    pointer_hash=shared['pointer_hash'],shared_manifests=shared['manifests'],card_evidence=binding['card_evidence'],
                    config_hash=fingerprint(get_config()))
                state=dict(shared_state='pending',generation=result['next_generation'],publication_id=str(uuid4()),schema_version=after.get('schema_version',1),
                    published_at=stamp,publisher_instance_id=get_config()['publisher_instance_id'],snapshot=after,
                    input_revision=pp._revision(con,for_plan=True),error=None,recovery=recovery)
                con.execute('INSERT OR REPLACE INTO config VALUES (?,?)',(MEMORY,pp.dumps(shared['memory'])))
                con.execute('INSERT INTO config VALUES (?,?)',('plan_recovery_consumed:'+value['id'],pp.dumps(request_id)))
                public={k:v for k,v in state.items() if k not in ('snapshot','input_revision')}
                public.update(local_state='saved',pending=True)
                con.execute('INSERT INTO config VALUES (?,?)',(RECEIPT+request_id,pp.dumps(dict(request_hash=request_hash,result=public))))
                con.execute("INSERT OR REPLACE INTO config VALUES ('plan_publication',?)",(pp.dumps(state),))
                con.execute("INSERT OR REPLACE INTO config VALUES ('plan_publication_status',?)",(pp.dumps(public),))
        published=pp._publish_plan()
        if published['shared_state']=='published':
            with database.get_db() as con:
                clear_review(con,value['id'])
            published=pp.publication_status()
            with database.get_db() as con:
                receipt=setting(con,RECEIPT+request_id)
                receipt['result']=published
                con.execute('UPDATE config SET value=? WHERE key=?',(pp.dumps(receipt),RECEIPT+request_id))
        return published
