"""Cumulative six-package publication. Only current.json makes files visible."""
import hashlib
import json
import os
import uuid
import time
from pathlib import Path

from exchange_v1 import (_safe_file, read_publication, validate_card_projection,
                         immutable_card_projection, card_assignment_evidence)
from registry import Registry, dumps, now, lifecycle_capability, validate_lifecycle
from catalog_exchange import card_projection,read_catalog_publication
from runtime_config import require_isolated_path
from protocol_time import protocol_time

UNITS=('JJ','HGX','PQ','CG','ZL')
_UNSET=object()


def _write_new(root,relative,payload):
    path=_safe_file(root,relative)
    os.makedirs(os.path.dirname(path),exist_ok=True)
    if os.path.exists(path):
        if Path(path).read_bytes()!=payload: raise ValueError('不可变版本文件已存在且内容不同')
        return
    temp=path+'.tmp-'+str(uuid.uuid4())
    try:
        with open(temp,'xb') as f: f.write(payload);f.flush();os.fsync(f.fileno())
        if Path(temp).read_bytes()!=payload: raise ValueError('写入校验失败')
        os.replace(temp,path)
    finally:
        if os.path.exists(temp): os.remove(temp)


class Publisher:
    def __init__(self,registry=None):
        self.store=registry or Registry()
        self.root=self.store.config['share_root']

    def status(self):
        from errors import safe_diagnostic
        worker=getattr(self.store,'automatic_backup_worker',None)
        try:result=self._status()
        except (OSError,ValueError,KeyError,TypeError,__import__('sqlite3').Error) as exc:
            if not worker:raise
            # Read failure is not permission to claim a safe catalog or coverage.
            result=dict(confirmed_cards=None,local_state='unknown',needs_check=True,
                        catalog_v2_enabled=False,catalog_v2_gate_error='状态库不可读，请核查服务日志',
                        shared_state='unknown',generation=None,error='状态库不可读，请核查服务日志',
                        automatic_backup=dict(requested=None,covered=None,status_error=safe_diagnostic(exc)))
        backup=result['automatic_backup']
        if worker:backup.update(worker.runtime_status())
        backup['mirror_configured']=bool(self.store.config.get('backup_mirror_dir'))
        if not backup['mirror_configured']:backup['mirror_error']='未配置异盘备份，异盘覆盖仍有缺口'
        def safe(value):
            if isinstance(value,dict):return {k:safe(v) for k,v in value.items()}
            if isinstance(value,list):return [safe(v) for v in value]
            return safe_diagnostic(value) if isinstance(value,str) else value
        result=safe(result);backup=result['automatic_backup']
        # Scrub values before serializing compatibility aliases; an entire JSON
        # array must never be truncated or modified as a diagnostic string.
        backup['cleanup_errors']=dumps(backup['cleanup']['errors']) if backup.get('cleanup') else None
        backup['mirror_retry_packages']=backup.get('mirror_retry_paths') or []
        backup['mirror_retry_paths']=dumps(backup['mirror_retry_packages']) if 'mirror_retry_paths' in backup else None
        return result

    def reception_status(self):
        """Read receipts only. Does not publish, collect, or change registry state."""
        from task_receive_core import read_receipt
        current=self._status()
        expected=dict(publisher_instance_id=self.store.config['publisher_instance_id'],
                      publication_id=current.get('publication_id'),generation=current.get('generation'))
        if current.get('shared_state')!='published' or current.get('needs_check'):
            expected={}
        bindings=self.store.config.get('task_receivers',{})
        return {module:read_receipt(self.root,module,bindings.get(module),expected)
                for module in ('ReportPanel','PlanningPanel')}

    def _status(self):
        with self.store.transaction() as con:
            latest=con.execute("SELECT json_extract(value,'$.publication_id') AS publication_id,json_extract(value,'$.generation') AS generation,json_extract(value,'$.state') AS state,json_extract(value,'$.error') AS error,json_extract(value,'$.input_revision') AS input_revision FROM meta WHERE key='publication_status'").fetchone()
            count=int(con.execute("SELECT value FROM meta WHERE key='confirmed_card_count'").fetchone()[0])
            revision=Registry.catalog_revision(con)
            needs_check=con.execute("SELECT value FROM meta WHERE key='publication_needs_check'").fetchone()
            backup_meta=dict(con.execute("SELECT key,value FROM meta WHERE key IN ('backup_requested','backup_covered')"))
            backup=con.execute("SELECT value FROM meta WHERE key='automatic_backup_status'").fetchone()
            cleanup=con.execute("SELECT json_extract(value,'$.errors') FROM meta WHERE key='retention_status'").fetchone()
            retention=dict(con.execute("SELECT key,value FROM meta WHERE key IN ('retention_due_at','retention_requested','retention_status','retention_failure_count')"))
            enabled,gate_error=self.store.lifecycle_gate(con)
            shared_state=latest['state'] if latest and latest['input_revision']==revision else 'pending' if count else 'never_published'
            if needs_check and needs_check[0]=='1' and shared_state=='published': shared_state='pending'
            return dict(confirmed_cards=count,local_state='confirmed' if count else 'empty',
                needs_check=bool(needs_check and needs_check[0]=='1'),catalog_v2_enabled=enabled,catalog_v2_gate_error=gate_error,
                shared_state=shared_state,
                publication_id=latest['publication_id'] if latest else None,generation=latest['generation'] if latest else 0,
                error=latest['error'] if latest else None,
                automatic_backup=dict(json.loads(backup[0]) if backup else {},requested=int(backup_meta.get('backup_requested',0)),covered=int(backup_meta.get('backup_covered',0))),
                retention_errors=cleanup[0] if cleanup else None,
                version_cleanup=dict(json.loads(retention.get('retention_status','{}')),pending=retention.get('retention_requested')=='1',next_retry_at=float(retention.get('retention_due_at',0)),failure_count=int(retention.get('retention_failure_count',0))))

    def _reserve(self):
        with self.store.transaction() as con:
            Registry.require_ready(con)
            schema=2 if self.store.lifecycle_gate(con)[0] else 1
            high=int(con.execute("SELECT value FROM meta WHERE key='catalog_schema_high_water'").fetchone()[0])
            if schema==1 and (high==2 or con.execute("SELECT 1 FROM card_lifecycle WHERE status='revoked' LIMIT 1").fetchone()):raise ValueError('已有V2状态或撤销，不能退回V1；请核查三个消费者能力配置')
            source=con.execute("SELECT value FROM meta WHERE key='publisher_instance_id'").fetchone()
            instance=source[0] if source else self.store.config['publisher_instance_id']
            if not source: con.execute("INSERT INTO meta VALUES ('publisher_instance_id',?)",(instance,))
            cards=[card_projection(dict(json.loads(r[0]),lifecycle=dict(status=r[1],revision=r[2],changed_at=r[3])),schema) for r in con.execute('SELECT body_json,status,revision,changed_at FROM cards JOIN card_lifecycle USING(sfc) ORDER BY sfc')]
            if not cards: raise ValueError('尚无已确认有效卡，不能发布草稿')
            content_hash=hashlib.sha256(dumps(cards).encode('utf-8')).hexdigest()
            revision=Registry.catalog_revision(con)
            # Reserve durably before contacting the shared root; a disconnected drive
            # must not lose the local confirmation or retry identity.
            active=con.execute("SELECT * FROM publications WHERE state IN ('pending','failed') ORDER BY generation LIMIT 1").fetchone()
            if active:
                frozen=json.loads(active['body_json'])
                if hashlib.sha256(dumps(frozen['cards']).encode('utf-8')).hexdigest()!=active['content_hash']:raise ValueError('待发布输入校验失败，保留登记库')
                incoming={c['sfc']:c for c in cards}
                if frozen.get('schema_version',1)==schema and all(incoming.get(c['sfc'])==card_projection(c,schema) for c in frozen['cards']):return dict(active)
                # Controlled local repair changed an existing input: it cannot reuse
                # an immutable job's identity. Pure new confirmations keep that job.
                con.execute("UPDATE publications SET state='superseded',body_json=? WHERE publication_id=?",(dumps({k:v for k,v in frozen.items() if k!='cards'}),active['publication_id']))
            active=con.execute("SELECT * FROM publications WHERE content_hash=? AND state='published' ORDER BY generation DESC LIMIT 1",(content_hash,)).fetchone()
            if active:
                job=json.loads(active['body_json']);job.update(cards=cards,input_revision=revision)
                return dict(active,body_json=dumps(job))
            generation=int(con.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0])+1
            job=dict(schema_version=schema,publication_id=str(uuid.uuid4()),generation=generation,cards=cards,publisher_instance_id=instance,published_at=now(),input_revision=revision,card_count=len(cards),exchange_projection=True,protocol_time_format=1)
            con.execute("UPDATE meta SET value=? WHERE key='catalog_schema_high_water'",(str(max(high,schema)),))
            con.execute("UPDATE meta SET value=? WHERE key='generation'",(str(generation),))
            con.execute("INSERT INTO publications VALUES (?,?,?,?,'pending',NULL,?)",(job['publication_id'],generation,content_hash,dumps(job),job['published_at']))
            return dict(publication_id=job['publication_id'],generation=generation,content_hash=content_hash,body_json=dumps(job))

    def publish_catalog(self):
        with self.store.publication_guard():
            return self._publish_catalog_serial()

    def preview_takeover(self,original_hashes,**options):
        from recovery import preview
        return preview(self.store,original_hashes,**options)[0]

    def confirm_takeover(self,token,original_hashes,actor,**options):
        from recovery import confirm
        return confirm(self.store,token,original_hashes,actor,**options)

    def preview_original_takeover(self,original_files,**options):
        from recovery import preview
        return preview(self.store,{},original_files,**options)[0]

    def confirm_original_takeover(self,token,original_files,actor,**options):
        from recovery import confirm
        return confirm(self.store,token,{},actor,original_files,**options)

    def _publish_catalog_serial(self):
        row=self._reserve()
        # Persist a recovered high-water reservation before any shared writes.
        # A crash after current.json cannot discard the new retry identity.
        try:
            pointer=_safe_file(self.root,'current.json')
            if os.path.isfile(pointer):
                current=read_catalog_publication(self.root,'current.json')
                with self.store.transaction() as con:
                    latest=dict(con.execute('SELECT * FROM publications WHERE publication_id=?',(row['publication_id'],)).fetchone())
                    job=json.loads(row['body_json'])
                    if (current['pointer']['publication_id']!=job['publication_id']
                            and current['pointer']['generation']>=job['generation']
                            and current['packages'][0]['manifest']['publisher_instance_id']==job['publisher_instance_id']
                            and (getattr(self.store,'restored_copy',False) or self._needs_check(con))):
                        high=max(current['pointer']['generation'],int(con.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0]))
                        job.update(generation=high+1,publication_id=str(uuid.uuid4()),published_at=now())
                        con.execute("UPDATE publications SET state='superseded' WHERE publication_id=?",(row['publication_id'],))
                        con.execute("UPDATE meta SET value=? WHERE key='generation'",(str(job['generation']),))
                        con.execute("INSERT INTO publications VALUES (?,?,?,?,'pending',NULL,?)",(job['publication_id'],job['generation'],row['content_hash'],dumps(job),job['published_at']))
                        row=dict(publication_id=job['publication_id'],generation=job['generation'],body_json=dumps(job))
        except (OSError,ValueError):
            pass  # Record the shared read failure below; do not switch any pointer.
        job=json.loads(row['body_json']);result=dict(publication_id=job['publication_id'],generation=job['generation'],local_state='confirmed')
        try:
            require_isolated_path(self.root,self.store.config)
            pointer_path=_safe_file(self.root,'current.json')
            expected_pointer=Path(pointer_path).read_bytes() if os.path.isfile(pointer_path) else None
            if os.path.lexists(pointer_path):
                current=read_catalog_publication(self.root,'current.json');manifest=current['packages'][0]['manifest']
                if current['pointer']['schema_version']>job.get('schema_version',1):raise ValueError('共享已发布V2，禁止退回V1')
                if Path(pointer_path).read_bytes()!=expected_pointer:raise ValueError('共享指针在校验期间已变化，禁止覆盖')
                if manifest['publisher_instance_id']!=job['publisher_instance_id']: raise ValueError('共享来源实例不同，请显式核查绑定')
                incoming={c['sfc']:c for c in job['cards']}
                catalog=next(json.loads(b) for p in current['packages'] for b in p['files'].values() if 'unit_code' not in json.loads(b))
                for c in catalog['cards']:
                    candidate=incoming.get(c['sfc'])
                    if candidate is None: raise ValueError('恢复登记库缺少共享版已确认卡，请使用更新的完整备份')
                    if (immutable_card_projection(candidate)!=immutable_card_projection(c)
                            or card_assignment_evidence(candidate)!=card_assignment_evidence(c)):
                        raise ValueError('恢复登记与共享版已确认内容、归属或分配证据冲突')
                    old_lifecycle=validate_lifecycle(c.get('lifecycle',dict(status='active',revision=1,changed_at=None)))
                    new_lifecycle=validate_lifecycle(candidate.get('lifecycle',dict(status='active',revision=1,changed_at=None)))
                    if new_lifecycle['revision']<old_lifecycle['revision'] or (new_lifecycle['revision']==old_lifecycle['revision'] and new_lifecycle!=old_lifecycle) or (old_lifecycle['status']=='revoked' and new_lifecycle['status']!='revoked'):raise ValueError('源卡生命周期与共享冲突或倒退，须受控核查')
                if current['pointer']['publication_id']==job['publication_id']:
                    expected=self._package_payloads(job)
                    actual={name:raw for part in current['packages'] for name,raw in part['files'].items()}
                    manifests={part['manifest']['files'][0]['path']:part['manifest'] for part in current['packages']}
                    if (actual!={path:payload for path,payload,_,_ in expected}
                            or manifests!={path:manifest for path,_,_,manifest in expected}):
                        raise ValueError('同一发布版本的不可变文件与本地发布记录不同')
                    self._mark_published(job,result)
                    return dict(result,shared_state='published')
                if current['pointer']['generation']>=job['generation']:
                    raise ValueError('共享版本在准备期间已变化，请重试，禁止覆盖较新生成号')
            self._publish(job,expected_pointer)
            self._mark_published(job,result)
            return dict(result,shared_state='published')
        except (OSError,ValueError,KeyError,StopIteration) as exc:
            with self.store.transaction() as con:
                con.execute("UPDATE publications SET state='failed',error=?,body_json=? WHERE publication_id=?",(str(exc),dumps(job),job['publication_id']))
            return dict(result,shared_state='failed',error=str(exc),code=getattr(exc,'code','publish_failed'),message=str(exc),details=dict(publication_id=job['publication_id']))

    def _mark_published(self,job,result):
        checksum=hashlib.sha256(dumps(job['cards']).encode('utf-8')).hexdigest()
        with self.store.transaction() as con:
            row=con.execute('SELECT content_hash,body_json,state FROM publications WHERE publication_id=?',(job['publication_id'],)).fetchone()
            if not row or row['content_hash']!=checksum:raise ValueError('本地发布预留已变化，请核查')
            # Re-read local revision after IO. Never label newer confirmations with
            # this frozen snapshot's revision; status will continue to show pending.
            revision=Registry.catalog_revision(con)
            metadata={k:v for k,v in job.items() if k!='cards'}
            if revision==job['input_revision']:metadata['input_revision']=revision
            con.execute("UPDATE publications SET state='published',error=NULL,body_json=? WHERE publication_id=?",(dumps(metadata),job['publication_id']))
            Registry.require_ready(con)
            if row['state']!='published':Registry.record(con,'catalog_published','本机发布',result)
            con.execute("INSERT OR REPLACE INTO meta VALUES ('retention_requested','1')")
            con.execute("INSERT OR REPLACE INTO meta VALUES ('retention_due_at','0')")

    def cleanup_versions(self):
        with self.store.publication_guard():return self._cleanup_versions()

    def _cleanup_versions(self):
        # Independently scheduled by the background worker, outside confirmation IO.
        from retention import rotate_versions
        with self.store.transaction() as con:
            requested=con.execute("SELECT value FROM meta WHERE key='retention_requested'").fetchone()
            due=con.execute("SELECT value FROM meta WHERE key='retention_due_at'").fetchone()
            if due and time.time()<float(due[0]):return dict(unchanged=True)
            if not requested:return dict(unchanged=True)
            protected=[r[0] for r in con.execute("SELECT publication_id FROM publications WHERE state IN ('pending','failed')")]
        cfg=self.store.config
        options=dict(keep=cfg.get('version_keep',20),grace_hours=cfg.get('version_grace_hours',24),protected=protected+cfg.get('restore_protected_publications',[]))
        preview=rotate_versions(self.root,'current.json',**options)
        cleanup=rotate_versions(self.root,'current.json',apply=True,**options) if not preview['errors'] else preview
        with self.store.transaction() as con:
            con.execute("INSERT OR REPLACE INTO meta VALUES ('retention_status',?)",(dumps(cleanup),))
            row=con.execute("SELECT value FROM meta WHERE key='retention_failure_count'").fetchone()
            failures=(int(row[0]) if row else 0)+1 if cleanup['errors'] else 0
            con.execute("INSERT OR REPLACE INTO meta VALUES ('retention_failure_count',?)",(str(failures),))
            if not cleanup['errors']:con.execute("INSERT OR REPLACE INTO meta VALUES ('retention_requested','0')")
            con.execute("INSERT OR REPLACE INTO meta VALUES ('retention_due_at',?)",(str(time.time()+(60 if cleanup['errors'] else 3600)),))
        worker=getattr(self.store,'automatic_backup_worker',None)
        if worker:
            for error in cleanup['errors']:worker._log('共享版本清理失败',error)
        return cleanup

    @staticmethod
    def _needs_check(con):
        row=con.execute("SELECT value FROM meta WHERE key='publication_needs_check'").fetchone()
        return bool(row and row[0]=='1')

    def _package_payloads(self,job):
        schema=job.get('schema_version',1)
        if schema not in (1,2) or type(schema) is not int:raise ValueError('源发布协议版本无效')
        cards=[card_projection(card,schema) for card in job['cards']]
        # Only new durable jobs opt in. Old pending/published jobs reproduce identical bytes/hash.
        if job.get('protocol_time_format')==1 and schema==2:
            for card in cards:
                value=card['lifecycle']['changed_at']
                if value is not None:card['lifecycle']['changed_at']=protocol_time(value)
        publication_id=job['publication_id'];generation=job['generation']
        roles=[('流程卡目录',dict(schema_version=schema,cards=cards))]
        for unit in UNITS:
            selected=[]
            for card in cards:
                ids=[o['card_op_id'] for o in card['operations'] if o['unit_code']==unit]
                if ids: selected.append(dict(sfc=card['sfc'],card_op_ids=ids))
            roles.append(('生产任务/'+unit,dict(schema_version=schema,unit_code=unit,task_publication_id=publication_id,task_generation=generation,cards=selected)))
        result=[]
        for directory,data in roles:
            stem=directory+'/versions/'+str(generation)+'-'+publication_id
            data_path=stem+'.json';payload=dumps(data).encode('utf-8')
            manifest=dict(schema_version=schema,publisher='CardParser',publisher_instance_id=job['publisher_instance_id'],
                publication_id=publication_id,generation=generation,published_at=job['published_at'],
                files=[dict(path=data_path,size=len(payload),sha256=hashlib.sha256(payload).hexdigest())])
            result.append((data_path,payload,stem+'.manifest.json',manifest))
        return result

    def _publish(self,job,expected_pointer=_UNSET):
        pointer_path=_safe_file(self.root,'current.json')
        previous=expected_pointer if expected_pointer is not _UNSET else Path(pointer_path).read_bytes() if os.path.isfile(pointer_path) else None
        packages=[]
        for data_path,payload,name,manifest in self._package_payloads(job):
            _write_new(self.root,data_path,payload)
            _write_new(self.root,name,dumps(manifest).encode('utf-8'));packages.append(name)
        publication_id=job['publication_id'];generation=job['generation']
        pointer=dict(schema_version=job.get('schema_version',1),publication_id=publication_id,generation=generation,packages=packages)
        temp='pointer-'+publication_id+'.tmp';path=_safe_file(self.root,temp)
        try:
            with open(path,'wb') as f: f.write(dumps(pointer).encode('utf-8'));f.flush();os.fsync(f.fileno())
            read_catalog_publication(self.root,temp)
            seen=Path(pointer_path).read_bytes() if os.path.isfile(pointer_path) else None
            if seen!=previous:raise ValueError('共享指针在准备期间已变化，禁止覆盖')
            os.replace(path,_safe_file(self.root,'current.json'))
        finally:
            if os.path.exists(path): os.remove(path)


def publish_catalog(): return Publisher().publish_catalog()


def align_published_assignment_evidence(local_card, published_card):
    """Prepare a source-only controlled takeover; no writes, publication or audit.

    The step-18 caller must verify the complete same-source package, show these
    differences for human confirmation and save the aligned card plus audit in
    one local transaction. Ordinary publication and consumers never call this.
    """
    from copy import deepcopy
    if immutable_card_projection(local_card)!=immutable_card_projection(published_card):
        raise ValueError('接管卡业务内容或部门冲突，不能对齐分配证据')
    local=card_assignment_evidence(local_card)
    published=card_assignment_evidence(published_card)
    differences=[dict(card_op_id=oid,before=local[oid],after=published[oid])
                 for oid in published if local[oid]!=published[oid]]
    result=deepcopy(local_card)
    for op in result['operations']: op.update(published[op['card_op_id']])
    validate_card_projection(result)
    return result,differences
