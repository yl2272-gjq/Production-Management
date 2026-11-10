"""Explicit source-only recovery. Shared snapshots never rebuild other authorities."""
import hashlib
import json
from pathlib import Path
from registry import Registry, dumps, now, actor_value, prepare_missing_original, validate_lifecycle, original_path
from catalog_exchange import read_catalog_publication, card_projection
from publication import align_published_assignment_evidence


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf8')).hexdigest()


def preview(store, original_hashes, original_files=None, unknown_sfcs=None):
    if not isinstance(original_hashes,dict):raise ValueError('原件hash清单格式错误')
    unknown_sfcs=[] if unknown_sfcs is None else unknown_sfcs
    if (not isinstance(unknown_sfcs,list) or any(not isinstance(s,str) or not s for s in unknown_sfcs)
            or len(set(unknown_sfcs))!=len(unknown_sfcs)):raise ValueError('须逐卡填写文件指纹未知的SFC')
    if set(unknown_sfcs)&set(original_hashes):raise ValueError('已知hash不能声明为未知')
    root=Path(store.config['share_root']);pointer=root/'current.json'
    # Missing/inaccessible pointer is not evidence of an empty source.
    raw=pointer.read_bytes();shared=read_catalog_publication(str(root),'current.json')
    if pointer.read_bytes()!=raw:raise ValueError('共享指针已变化，请重新预览')
    index=shared['pointer'];schema=index['schema_version']
    if len(shared['packages'])!=6:raise ValueError('必须核查完整六包')
    manifests=[p['manifest'] for p in shared['packages']]
    source=manifests[0]['publisher_instance_id']
    if any(m['publisher']!='CardParser' or m['publisher_instance_id']!=source for m in manifests):raise ValueError('六包来源不一致')
    bodies=[json.loads(next(iter(p['files'].values()))) for p in shared['packages']]
    catalogs=[b for b in bodies if 'unit_code' not in b]
    tasks={b['unit_code']:b for b in bodies if 'unit_code' in b}
    if len(catalogs)!=1 or set(tasks)!={'JJ','HGX','PQ','CG','ZL'}:raise ValueError('六包角色不完整')
    cards=catalogs[0]['cards']
    if len({c['sfc'] for c in cards})!=len(cards):raise ValueError('共享SFC重复')
    for c in cards:card_projection(c,schema)
    found={};file_evidence=[]
    from runtime_config import require_isolated_path
    from backup import hash_file,plain_backup_path
    from pipeline import parse_batch
    for path in original_files or []:
        path=require_isolated_path(str(path),store.config);plain_backup_path(path)
        checksum=hash_file(path);batch=parse_batch([path])
        if hash_file(path)!=checksum:raise ValueError('原件解析期间变化')
        if (not batch.get('cards') or batch.get('errors') or batch.get('conflicts')
                or any(c.get('errors') or not c.get('content_hash') for c in batch['cards'])):
            raise ValueError('提供的原件解析失败或业务冲突，不能降级为无原件声明')
        file_evidence.append(dict(path=path,sha256=checksum))
        for c in batch['cards']:
            if c.get('errors') or not c.get('content_hash'):continue
            if c['sfc'] in found:raise ValueError('找回原件SFC重复，请逐份核查')
            found[c['sfc']]=dict(card=c,path=path,sha256=checksum)
    for unit,b in tasks.items():
        expected=[dict(sfc=c['sfc'],card_op_ids=[o['card_op_id'] for o in c['operations'] if o['unit_code']==unit]) for c in cards if any(o['unit_code']==unit for o in c['operations'])]
        if b['cards']!=expected:raise ValueError('六包工序关联不一致')
    with store.transaction() as con:
        meta=dict(con.execute('SELECT key,value FROM meta'))
        local={}
        for body,status,revision,at in con.execute('SELECT body_json,status,revision,changed_at FROM cards JOIN card_lifecycle USING(sfc)'):
            card=dict(json.loads(body),lifecycle=dict(status=status,revision=revision,changed_at=at));local[card['sfc']]=card
        audit_high=con.execute('SELECT COALESCE(MAX(id),0) FROM audit').fetchone()[0]
    if unknown_sfcs and meta.get('publication_needs_check')!='1':raise ValueError('文件指纹未知仅允许在恢复核查门控中接回')
    if source!=meta.get('publisher_instance_id',store.config['publisher_instance_id']) or source!=store.config['publisher_instance_id']:raise ValueError('来源实例不同，禁止接管')
    if schema<int(meta['catalog_schema_high_water']):raise ValueError('共享schema倒退，禁止接管')
    missing=[];changes=[];prepared=[]
    for published in cards:
        sfc=published['sfc'];incoming=validate_lifecycle(published.get('lifecycle',dict(status='active',revision=1,changed_at=None)))
        previous=local.get(sfc)
        if previous is None:
            if sfc in found:
                original=found[sfc];c=original['card']
                if c['content_hash']!=published['content_hash']:raise ValueError('找回原件业务内容冲突')
                evidence={o['card_op_id']:o for o in published['operations']}
                for op in c['operations']:
                    if op['card_op_id'] not in evidence:raise ValueError('找回原件工序身份冲突')
                    op.update({k:evidence[op['card_op_id']][k] for k in ('unit_code','assignment_source','ledger_revision')})
                c,_=align_published_assignment_evidence(c,published)
                c.update(original_status='available',source_archive_sha256=original['sha256'])
                prepared.append(dict(card=c,lifecycle=incoming,new=True,missing=False,original=original))
                changes.append(dict(sfc=sfc,before=None,after=incoming,assignment_changes=[]))
                continue
            checksum=original_hashes.get(sfc)
            if sfc not in unknown_sfcs:original_path('unused',checksum)
            missing.append(sfc);prepared.append(dict(card=published,lifecycle=incoming,new=True,missing=True,expected_sha256=checksum))
            changes.append(dict(sfc=sfc,before=None,after=incoming,assignment_changes=[]))
            continue
        aligned,diff=align_published_assignment_evidence(previous,published)
        before=validate_lifecycle(previous['lifecycle'])
        if incoming['revision']==before['revision'] and incoming!=before:raise ValueError('同修订生命周期冲突')
        chosen=incoming if incoming['revision']>before['revision'] else before
        if before['status']=='revoked' and chosen['status']!='revoked':raise ValueError('撤销不能复活')
        changes.append(dict(sfc=sfc,before=before,after=chosen,assignment_changes=diff))
        prepared.append(dict(card=aligned,lifecycle=chosen,missing=False))
    if set(unknown_sfcs)-set(missing):raise ValueError('未知指纹声明必须对应本次无原件接回卡')
    value=dict(source_instance=source,generation=index['generation'],publication_id=index['publication_id'],schema_version=schema,
        published_at=manifests[0]['published_at'],missing_sfcs=missing,changes=changes,
        local_only_sfcs=sorted(set(local)-{c['sfc'] for c in cards}),original_hashes=original_hashes,
        local_revision=int(meta['catalog_revision']),ledger_revision=int(meta['ledger_revision']),epoch=meta['backup_epoch'],audit_high=audit_high,
        local_generation=int(meta['generation']),pointer_sha256=hashlib.sha256(raw).hexdigest(),
        package_checksums=[m['files'] for m in manifests],scope='仅卡登记；缺失原件显式声明；不重造草稿、台账历史、旧审计、账号、报工、回执或计划')
    value['unknown_hash_sfcs']=sorted(unknown_sfcs)
    value['original_files']=file_evidence
    value['business']=[dict(sfc=c['sfc'],task_no=c.get('task_no'),material_code=c.get('material_code'),
                            quantity=c['quantity'],operations=[{k:o[k] for k in ('card_op_id','procedure_code','unit_code','assignment_source','ledger_revision')} for o in c['operations']]) for c in cards]
    value['token']=fingerprint(value)
    return value,prepared


def confirm(store,token,original_hashes,actor,original_files=None,unknown_sfcs=None,reason=None,acknowledged=False):
    actor=actor_value(actor)
    if unknown_sfcs and (acknowledged is not True or not isinstance(reason,str) or not reason.strip()):raise ValueError('须填写缺原件原因并二次确认已逐卡核对完整六包')
    with store.backup_guard(),store.publication_guard(),store.lock:
        value,prepared=preview(store,original_hashes,original_files,unknown_sfcs)
        if not isinstance(token,str) or token!=value['token']:raise ValueError('预览后数据已变化，请重新核查')
        from backup import RegistryBackup
        safety=Path(store.config['backup_dir'])/('before-takeover-'+__import__('uuid').uuid4().hex+'.db')
        RegistryBackup(store).backup_registry(safety)
        # Safety IO may be slow; re-read all shared evidence before the transaction.
        latest,_=preview(store,original_hashes,original_files,unknown_sfcs)
        if latest['token']!=token:raise ValueError('安全备份期间数据已变化，请重新核查')
        archived=store.prepare_archive_inputs([v['path'] for v in value['original_files']])
        if {v['file']:v['sha256'] for v in archived}!={v['path']:v['sha256'] for v in value['original_files']}:raise ValueError('原件归档期间变化')
        with store.transaction() as con:
            for item in archived:con.execute('INSERT OR IGNORE INTO originals VALUES (?,?,?,NULL)',(item['sha256'],item['size'],Path(item['file']).name))
            for item in prepared:
                card=item['card'];sfc=card['sfc'];state=item['lifecycle']
                if item.get('new'):
                    if item['missing']:card=prepare_missing_original(card,item['expected_sha256'],source_instance=value['source_instance'],publication_id=value['publication_id'],actor=actor,unknown=sfc in value['unknown_hash_sfcs'],reason=reason)
                    else:card['original_recovery']=dict(source_instance=value['source_instance'],publication_id=value['publication_id'],actor=actor,at=now(),verification='reparsed_original')
                    con.execute('INSERT INTO cards VALUES (?,?,?,?,?,?)',(sfc,card['content_hash'],dumps(card),'recovered:'+value['publication_id'],now(),actor))
                    for op in card['operations']:con.execute('INSERT INTO card_ops VALUES (?,?,?,?,?)',(op['card_op_id'],sfc,op['seq'],op['procedure_code'],op['unit_code']))
                else:con.execute('UPDATE cards SET body_json=? WHERE sfc=?',(dumps(card),sfc))
                con.execute('UPDATE card_lifecycle SET status=?,revision=?,changed_at=? WHERE sfc=?',(state['status'],state['revision'],state['changed_at'],sfc))
            # Old frozen attempts must not be reused after evidence alignment.
            for pid,body in con.execute("SELECT publication_id,body_json FROM publications WHERE state!='superseded'").fetchall():
                job=json.loads(body);job.pop('cards',None)
                con.execute("UPDATE publications SET state='superseded',body_json=? WHERE publication_id=?",(dumps(job),pid))
            con.execute("INSERT OR REPLACE INTO meta VALUES ('publisher_instance_id',?)",(value['source_instance'],))
            con.execute("UPDATE meta SET value=? WHERE key='generation'",(str(max(value['generation'],value['local_generation'])),))
            con.execute("UPDATE meta SET value=? WHERE key='catalog_schema_high_water'",(str(value['schema_version']),))
            con.execute("INSERT OR REPLACE INTO meta VALUES ('publication_needs_check','0')")
            Registry.record(con,'controlled_takeover',actor,dict(preview=value,safety_backup=str(safety),reason=reason))
            Registry._validate(con)
        return dict(ok=True,safety_backup=str(safety),missing_originals=value['missing_sfcs'],shared_state='pending')
