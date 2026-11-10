"""Self-contained SQLite backup: originals are deduplicated blobs in the registry."""
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from registry import Registry, SCHEMA_VERSION, dumps, now, original_path
from runtime_config import require_isolated_path


def plain_backup_path(path):
    """No link/junction component may redirect package or object IO."""
    import stat
    p=Path(path)
    for part in (p,)+tuple(p.parents):
        try:info=part.lstat()
        except FileNotFoundError:continue
        if stat.S_ISLNK(info.st_mode) or getattr(info,'st_file_attributes',0)&0x400:raise ValueError('备份路径不能含链接/重解析点: '+str(part))
    return p


def hash_file(path):
    digest=hashlib.sha256()
    with open(path,'rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
    return digest.hexdigest()


def copy_verified(source,target,checksum):
    plain_backup_path(source)
    target=plain_backup_path(target);target.parent.mkdir(parents=True,exist_ok=True)
    if target.is_symlink():raise ValueError('原件目标不能是链接')
    if target.exists():
        if hash_file(target)!=checksum:raise ValueError('已归档原件损坏，不覆盖')
        return
    temp=target.with_name(target.name+'.tmp-'+uuid.uuid4().hex)
    try:
        with open(source,'rb') as src,temp.open('xb') as dst:
            for block in iter(lambda:src.read(1024*1024),b''):dst.write(block)
            dst.flush();os.fsync(dst.fileno())
        if hash_file(temp)!=checksum:raise ValueError('复制原件hash不符')
        os.replace(temp,target)
    finally:
        if temp.exists():temp.unlink()


def copy_original_objects(source_database,target_database):
    with closing(sqlite3.connect(Path(source_database).as_uri()+'?mode=ro',uri=True)) as con:
        if con.execute('PRAGMA user_version').fetchone()[0]<6:return
        for checksum, in con.execute('SELECT sha256 FROM originals WHERE payload IS NULL'):
            copy_verified(original_path(source_database,checksum),original_path(target_database,checksum),checksum)


def validate_backup_manifest(path):
    plain_backup_path(path);plain_backup_path(str(path)+'.manifest.json')
    try:return _validate_backup_manifest(path)
    except (KeyError,TypeError) as exc:raise ValueError('备份清单损坏: '+str(path)+': '+str(exc)) from exc


def _validate_backup_manifest(path):
    manifest=Path(str(path)+'.manifest.json')
    if not manifest.exists():
        with closing(sqlite3.connect(path)) as con:
            if con.execute('PRAGMA user_version').fetchone()[0]>=6 and con.execute('SELECT COUNT(*) FROM originals WHERE payload IS NULL').fetchone()[0]:
                raise ValueError('外置原件备份缺少清单')
        return
    info=json.loads(manifest.read_text(encoding='utf8'))
    if info['sha256']!=hash_file(path):raise ValueError('备份清单数据库hash不符')
    with closing(sqlite3.connect(path)) as con:
        actual=[dict(sha256=r[0],size=r[1]) for r in con.execute('SELECT sha256,size FROM originals ORDER BY sha256')]
        if info['originals']!=actual:raise ValueError('备份原件清单不一致')
        missing=[dict(sfc=json.loads(r[0])['sfc'],expected_sha256=json.loads(r[0])['expected_original_sha256']) for r in con.execute('SELECT body_json FROM cards ORDER BY sfc') if json.loads(r[0]).get('original_status')=='missing']
        if info['missing_originals']!=missing or info['originals_complete']!=not_missing(missing):raise ValueError('缺原件清单不一致')


def not_missing(missing):return not bool(missing)


def validate_mirror_roots(primary,mirror,production=False):
    primary=os.path.normcase(os.path.abspath(primary));mirror=os.path.normcase(os.path.abspath(mirror))
    same_drive=os.path.splitdrive(primary)[0]==os.path.splitdrive(mirror)[0]
    if same_drive and os.path.commonpath((primary,mirror)) in (primary,mirror):raise ValueError('异盘副本目录不能与主备份重叠')
    if production and same_drive:raise ValueError('异盘备份需不同盘符')
    return True


class RegistryBackup:
    def __init__(self,registry=None): self.store=registry or Registry()

    def _complete_originals(self):
        # Old step04 drafts are preserved; archive their still-accessible originals
        # before claiming that a package is complete.
        with self.store.transaction() as con:
            batch_ids=[r[0] for r in con.execute('SELECT batch_id FROM batches')]
            available={r[0] for r in con.execute('SELECT sha256 FROM originals')}
            epoch=con.execute("SELECT value FROM meta WHERE key='backup_epoch'").fetchone()[0]
        for bid in batch_ids:
            # A single batch read/CAS is bounded; parse/copy/hash is outside the
            # business gate. Retry a concurrently edited batch using its new body.
            while True:
                with self.store.backup_guard(),closing(sqlite3.connect(Path(self.store.path).as_uri()+'?mode=ro',uri=True)) as con:
                    con.execute('BEGIN')
                    if con.execute("SELECT value FROM meta WHERE key='backup_epoch'").fetchone()[0]!=epoch:raise ValueError('补原件期间已恢复，旧任务停止')
                    row=con.execute('SELECT body_json FROM batches WHERE batch_id=?',(bid,)).fetchone()
                if row is None:break
                raw=row[0];b=json.loads(raw)
                if self._archive_batch(b,raw,available,epoch):break

    def _archive_batch(self,b,raw,available,epoch):
            sources=b.get('original_sources',[])
            refs={r['file']:r['sha256'] for r in sources}
            paths={c.get('source_location',{}).get('file') for c in b['cards']+b.get('conflicts',[]) if c.get('original_status')!='missing'}
            paths.update(e.get('file') for e in b.get('errors',[]) if e.get('file'))
            missing=[p for p in paths if p and refs.get(p) not in available]
            for p in missing:
                if not os.path.isfile(p): raise ValueError('原件不可访问且无归档，完整备份被阻止: '+p)
            archived=self.store.prepare_archive_inputs(missing)
            if archived:
                if any(refs.get(r['file'],r['sha256'])!=r['sha256'] for r in archived):raise ValueError('补归档原件与原引用hash不符')
                b['original_sources']=list({r['file']:r for r in sources+archived}.values())
                refs.update({r['file']:r['sha256'] for r in archived})
                for c in b['cards']+b.get('conflicts',[]):
                    p=c.get('source_location',{}).get('file')
                    if p in refs:c['source_archive_sha256']=refs[p]
                updated=dumps(b)
                with self.store.transaction() as con:
                    if con.execute("SELECT value FROM meta WHERE key='backup_epoch'").fetchone()[0]!=epoch:raise ValueError('补原件期间已恢复，旧任务不得写回')
                    if con.execute('SELECT body_json FROM batches WHERE batch_id=?',(b['batch_id'],)).fetchone()[0]!=raw:return False
                    for r in archived:con.execute('INSERT OR IGNORE INTO originals VALUES (?,?,?,NULL)',(r['sha256'],r['size'],os.path.basename(r['file'])))
                    con.execute('UPDATE batches SET body_json=? WHERE batch_id=? AND body_json=?',(updated,b['batch_id'],raw))
                available.update(r['sha256'] for r in archived)
            return True

    def backup_registry(self,target):
        target=require_isolated_path(str(target),self.store.config)
        if os.path.exists(target): raise ValueError('备份目标必须是新文件')
        self._complete_originals()
        temp=target+'.tmp-'+str(uuid.uuid4())
        try:
            self.store.backup(temp)
            with closing(sqlite3.connect(temp)) as con:
                Registry._validate(con)
                originals=con.execute('SELECT COUNT(*) FROM originals').fetchone()[0]
                cards=con.execute('SELECT COUNT(*) FROM cards').fetchone()[0]
                objects=[dict(sha256=r[0],size=r[1]) for r in con.execute('SELECT sha256,size FROM originals ORDER BY sha256')]
                missing=[dict(sfc=json.loads(r[0])['sfc'],expected_sha256=json.loads(r[0])['expected_original_sha256']) for r in con.execute('SELECT body_json FROM cards ORDER BY sfc') if json.loads(r[0]).get('original_status')=='missing']
            checksum=hash_file(temp)
            info=dict(path=target,schema_version=SCHEMA_VERSION,module_version='CardParser-step05-v1',original_count=originals,card_count=cards,sha256=checksum,originals=objects,missing_originals=missing,originals_complete=not_missing(missing))
            manifest_temp=Path(temp+'.manifest.json');manifest_temp.write_text(dumps(info),encoding='utf8')
            with self.store.backup_guard():
                os.replace(temp,target);os.replace(manifest_temp,target+'.manifest.json')
                validate_backup_manifest(target)
        finally:
            if os.path.exists(temp):os.remove(temp)
            if os.path.exists(temp+'.manifest.json'):os.remove(temp+'.manifest.json')
        return info

    def migrate_originals(self):
        """Explicit maintenance: copy/hash, restore a complete backup, then release BLOBs."""
        with self.store.backup_guard(),self.store.lock:
            with self.store.transaction() as con:
                rows=list(con.execute('SELECT rowid,sha256,size FROM originals WHERE payload IS NOT NULL'))
                for rowid,checksum,size in rows:
                    target=original_path(self.store.path,checksum);target.parent.mkdir(parents=True,exist_ok=True)
                    temp=target.with_name(checksum+'.migration-'+uuid.uuid4().hex)
                    try:
                        with con.blobopen('originals','payload',rowid,readonly=True) as blob,temp.open('xb') as stream:
                            for block in iter(lambda:blob.read(1024*1024),b''):stream.write(block)
                            stream.flush();os.fsync(stream.fileno())
                        if temp.stat().st_size!=size or hash_file(temp)!=checksum:raise ValueError('迁移原件hash不符')
                        if target.exists() and hash_file(target)!=checksum:raise ValueError('归档原件已损坏')
                        os.replace(temp,target)
                    finally:
                        if temp.exists():temp.unlink()
            root=Path(self.store.config['backup_dir']);root.mkdir(parents=True,exist_ok=True)
            package=root/('before-original-migration-'+uuid.uuid4().hex+'.db')
            self.backup_registry(package)
            target=root/('verify-original-migration-'+uuid.uuid4().hex)/'registry.db'
            recovered=Registry.restore_copy(package,target)
            with recovered.transaction() as con:Registry._validate(con)
            with self.store.transaction() as con:
                for _,checksum,size in rows:
                    path=original_path(self.store.path,checksum)
                    if not path.is_file() or path.stat().st_size!=size or hash_file(path)!=checksum:raise ValueError('释放BLOB前原件复核失败')
                    con.execute('UPDATE originals SET payload=NULL WHERE sha256=?',(checksum,))
                Registry._validate(con)
            return dict(restore_verified=True,released=len(rows),safety_backup=str(package),verification_copy=str(target),vacuum_executed=False)

    def preview_restore(self,package):
        from recovery import fingerprint
        package=require_isolated_path(str(package),self.store.config)
        plain_backup_path(package)
        if not Path(package).is_file():raise ValueError('恢复包不存在')
        with self.store.package_guard(package),closing(sqlite3.connect(Path(package).as_uri()+'?mode=ro',uri=True)) as con:
            Registry._validate(con);validate_backup_manifest(package)
            meta=dict(con.execute('SELECT key,value FROM meta'))
            version=con.execute('PRAGMA user_version').fetchone()[0]
            cards=con.execute('SELECT COUNT(*) FROM cards').fetchone()[0] if version>=2 else 0
            missing=[json.loads(r[0])['sfc'] for r in con.execute('SELECT body_json FROM cards') if json.loads(r[0]).get('original_status')=='missing'] if version>=2 else []
            row=con.execute('SELECT MAX(at) FROM audit').fetchone()
        with self.store.transaction() as con:
            local=dict(con.execute('SELECT key,value FROM meta'))
            local_audit=con.execute('SELECT COALESCE(MAX(id),0) FROM audit').fetchone()[0]
        value=dict(package=str(package),sha256=hash_file(package),schema_version=version,card_count=cards,
            source_instance=meta.get('publisher_instance_id'),generation=int(meta.get('generation',0)),
            last_event_at=row[0],missing_originals=missing,scope='本地卡登记、台账、草稿、原件引用、生命周期、审计与发布高水位；不恢复其他模块',
            local_revision=local['catalog_revision'],local_epoch=local['backup_epoch'],local_audit=local_audit)
        value['token']=fingerprint(value)
        return value

    def preview_attach_original(self,sfc,path):
        from pipeline import parse_batch
        from identity import card_fingerprint
        from recovery import fingerprint
        path=require_isolated_path(str(path),self.store.config);plain_backup_path(path)
        card=next((c for c in self.store.catalog() if c['sfc']==sfc),None)
        if not card or card.get('original_status')!='missing':raise ValueError('仅允许挂接明确缺原件卡')
        checksum=hash_file(path)
        if card['expected_original_sha256'] is not None and checksum!=card['expected_original_sha256']:raise ValueError('找回文件hash与预期原件不符')
        parsed=parse_batch([path])
        matches=[c for c in parsed['cards'] if c['sfc']==sfc and not c.get('errors')]
        if len(matches)!=1 or any(c['sfc']==sfc for c in parsed.get('conflicts',[])) or card_fingerprint(matches[0])!=card['content_hash']:
            raise ValueError('找回文件重新解析业务不符，保留缺失声明')
        if hash_file(path)!=checksum:raise ValueError('原件在解析期间变化，请重试')
        with self.store.transaction() as con:
            meta=dict(con.execute('SELECT key,value FROM meta'))
        value=dict(sfc=sfc,path=str(path),sha256=checksum,card=card,epoch=meta['backup_epoch'],revision=meta['catalog_revision'])
        value['token']=fingerprint(value)
        return value

    def attach_original(self,sfc,path,actor,expected_token=None):
        """Attach a recovered file only after file and freshly parsed business validation."""
        from registry import actor_value
        from pipeline import parse_batch
        from identity import card_fingerprint
        actor=actor_value(actor);path=require_isolated_path(str(path),self.store.config)
        plain_backup_path(path)
        with self.store.backup_guard(),self.store.lock:
            view=self.preview_attach_original(sfc,path)
            if (view['card']['expected_original_sha256'] is None or expected_token is not None) and expected_token!=view['token']:
                raise ValueError('请先重解析预览并逐卡确认，或原件/登记已变化')
            card=next((c for c in self.store.catalog() if c['sfc']==sfc),None)
            if not card or card.get('original_status')!='missing':raise ValueError('仅允许挂接明确缺原件卡')
            checksum=hash_file(path)
            if checksum!=view['sha256']:raise ValueError('原件在确认期间变化，请重新预览')
            if card['expected_original_sha256'] is not None and checksum!=card['expected_original_sha256']:raise ValueError('找回文件hash与预期原件不符')
            parsed=parse_batch([path])
            matches=[c for c in parsed['cards'] if c['sfc']==sfc and not c.get('errors')]
            if len(matches)!=1 or any(c['sfc']==sfc for c in parsed.get('conflicts',[])) or card_fingerprint(matches[0])!=card['content_hash']:
                raise ValueError('找回文件重新解析业务不符，保留缺失声明')
            records=self.store.prepare_archive_inputs([path])
            if len(records)!=1 or records[0]['sha256']!=checksum:raise ValueError('原件在解析期间变化，请重试')
            recovered=records[0]
            with self.store.transaction() as con:
                con.execute('INSERT OR IGNORE INTO originals VALUES (?,?,?,NULL)',(checksum,recovered['size'],Path(path).name))
                card.update(original_status='available',source_archive_sha256=checksum)
                verification='reparsed_business_confirmed' if card['expected_original_sha256'] is None else 'hash_and_reparsed_business'
                card['original_attachment']=dict(actor=actor,at=now(),sha256=checksum,verification=verification)
                con.execute('UPDATE cards SET body_json=? WHERE sfc=?',(dumps(card),sfc))
                Registry.record(con,'original_attached',actor,dict(sfc=sfc,sha256=checksum,verification=verification))
                Registry._validate(con)
            return dict(ok=True,sfc=sfc,sha256=checksum,original_status='available')

    def restore_registry(self,package,expected_token=None,actor='本机恢复操作员'):
        package=require_isolated_path(str(package),self.store.config)
        if os.path.realpath(package)==os.path.realpath(self.store.path): raise ValueError('恢复包不能是正在使用的数据库')
        candidate=self.store.path+'.restore-'+str(uuid.uuid4())+'.db'
        with self.store.backup_guard(),self.store.publication_guard(),self.store.lock:
            try:
                if expected_token is not None and self.preview_restore(package)['token']!=expected_token:raise ValueError('预览后数据已变化，请重新核查恢复范围')
                try:
                    recovered=Registry.restore_copy(package,candidate)
                    RegistryBackup(recovered)._complete_originals()
                except (sqlite3.DatabaseError,KeyError,TypeError) as exc:
                    raise ValueError('恢复包损坏或结构不完整，保留原库: '+str(exc)) from exc
                with self.store.transaction() as con:
                    high=int(con.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0])
                    identity=con.execute("SELECT value FROM meta WHERE key='publisher_instance_id'").fetchone()
                with recovered.transaction() as con:
                    restored_identity=con.execute("SELECT value FROM meta WHERE key='publisher_instance_id'").fetchone()
                    if identity and restored_identity and identity[0]!=restored_identity[0]: raise ValueError('恢复包发布来源与本地不一致，保留原库')
                    sequence=int(con.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0])
                    con.execute("UPDATE meta SET value=? WHERE key='generation'",(str(max(high,sequence)),))
                    con.execute("INSERT OR REPLACE INTO meta VALUES ('publication_needs_check','1')")
                    con.execute("INSERT OR REPLACE INTO meta VALUES ('backup_epoch',?)",(uuid.uuid4().hex,))
                    if identity and not restored_identity:con.execute("INSERT INTO meta VALUES ('publisher_instance_id',?)",(identity[0],))
                    Registry._validate(con)
                safety=os.path.join(self.store.config['backup_dir'],'before-restore-'+str(uuid.uuid4())+'.db')
                self.backup_registry(safety)
                with recovered.transaction() as con:
                    Registry.record(con,'registry_restored',actor,dict(package=package,safety_backup=safety,preview_token=expected_token))
                if any(os.path.exists(self.store.path+s) for s in ('-wal','-shm','-journal')): raise ValueError('本地库有运行日志，请停写后恢复')
                os.replace(candidate,self.store.path)
                return dict(path=self.store.path,schema_version=SCHEMA_VERSION,safety_backup=safety,local_state='restored',shared_state='pending',generation_high_water=max(high,sequence))
            finally:
                if os.path.exists(candidate):os.remove(candidate)

    def materialize_originals(self,directory):
        directory=require_isolated_path(str(directory),self.store.config)
        os.makedirs(directory,exist_ok=True);files=[]
        with self.store.transaction() as con:
            Registry._validate(con)
            for checksum,name,payload in con.execute('SELECT sha256,original_name,payload FROM originals ORDER BY sha256'):
                ext=Path(name).suffix.lower();ext=ext if ext in ('.xls','.pdf') else '.bin'
                path=require_isolated_path(os.path.join(directory,checksum+ext),self.store.config)
                if payload is None:
                    copy_verified(original_path(self.store.path,checksum),path,checksum)
                elif os.path.exists(path):
                    if Path(path).read_bytes()!=payload: raise ValueError('已存在的原件副本内容不同，保留文件')
                else:
                    with open(path,'xb') as f:f.write(payload)
                files.append(path)
        return dict(files=files)


def backup_registry(target):return RegistryBackup().backup_registry(target)
def restore_registry(package):return RegistryBackup().restore_registry(package)


class AutomaticBackup:
    """Persistent coalesced event debt + daily startup catch-up. Failures don't undo events."""
    def __init__(self,registry):
        import threading
        self.store=registry;self.stop_event=threading.Event();self.thread=None
        self.run_lock=threading.Lock()
        self.runtime_error=None;self.runtime_retry_at=0;self.runtime_failures=0
        self.runtime_last_failure_at=None
        self.runtime_state_lock=threading.Lock()
        # The HTTP Registry is the same object used by the running worker.
        registry.automatic_backup_worker=self

    def runtime_status(self):
        import time
        with self.runtime_state_lock:
            return dict(runtime_error=self.runtime_error,runtime_failure_count=self.runtime_failures,
                        runtime_last_failure_at=self.runtime_last_failure_at,
                        runtime_next_retry_at=time.time()+max(0,self.runtime_retry_at-time.monotonic()) if self.runtime_retry_at else 0)

    def _runtime_failure(self,exc):
        import time
        from errors import safe_diagnostic
        with self.runtime_state_lock:
            self.runtime_error=safe_diagnostic(exc);self.runtime_failures+=1
            self.runtime_last_failure_at=now()
            self.runtime_retry_at=time.monotonic()+min(3600,30*2**min(self.runtime_failures-1,7))
        self._log('状态记录失败，进程退避',self.runtime_error)

    def _log(self,phase,error=None):
        import logging
        from logging.handlers import RotatingFileHandler
        from errors import safe_diagnostic
        message='%s%s'%(phase,': '+safe_diagnostic(error) if error else '')
        if logging.getLogger().handlers:
            logging.getLogger('cnc.backup').log(logging.ERROR if error else logging.INFO,message)
        # A failed state DB never suppresses the service diagnostic. If the log
        # disk is also unavailable, stderr remains a live diagnostic sink.
        try:
            directory=Path(self.store.config['data_dir'])/'logs';directory.mkdir(parents=True,exist_ok=True)
            handler=RotatingFileHandler(directory/'backup.log',maxBytes=1024*1024,backupCount=3,encoding='utf8')
            handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
            try:handler.emit(logging.LogRecord('automatic_backup',logging.ERROR if error else logging.INFO,__file__,0,message,(),None))
            finally:handler.close()
        except OSError:
            import sys
            print('自动备份 '+message,file=sys.stderr,flush=True)

    def status(self):
        with self.store.transaction() as con:
            meta=dict(con.execute("SELECT key,value FROM meta WHERE key IN ('backup_requested','backup_covered','backup_epoch','automatic_backup_status')"))
        status=json.loads(meta.get('automatic_backup_status','{}'))
        return dict(status,requested=int(meta.get('backup_requested',0)),covered=int(meta.get('backup_covered',0)),epoch=meta['backup_epoch'])

    def _save(self,status,preserve_cleanup=False):
        with self.store.transaction() as con:
            if con.execute("SELECT value FROM meta WHERE key='backup_epoch'").fetchone()[0]!=status['epoch']:return False
            if preserve_cleanup:
                # A manual rotation may finish during lock-free backup work.
                # Merge its schedule in this existing status transaction too.
                row=con.execute("SELECT value FROM meta WHERE key='automatic_backup_status'").fetchone()
                current=json.loads(row[0]) if row else {}
                for key in ('cleanup','cleanup_pending','last_cleanup_at','cleanup_failure_count','cleanup_next_retry_at','cleanup_error_count'):
                    if key in current:status[key]=current[key]
                    else:status.pop(key,None)
            con.execute("INSERT OR REPLACE INTO meta VALUES ('automatic_backup_status',?)",(dumps(status),))
            return True

    @staticmethod
    def _cleanup_due(status):
        import time
        # Legacy cleanup_pending also meant persistent diagnostics. Without a
        # retry deadline it must respect the last hourly check, or initialize
        # once when no timestamp exists. Restart never resets this clock.
        deadline=(status.get('cleanup_next_retry_at',0) if status.get('cleanup_pending') else 0)
        if not deadline:
            last=status.get('last_cleanup_at')
            deadline=last+3600 if last is not None else 0
        return time.time()>=deadline

    def tick(self,force=False,date=None):
        import time
        if not force and time.monotonic()<self.runtime_retry_at:
            return dict(ok=False,deferred=True,last_error=self.runtime_error,process_backoff=True)
        try:
            result=self._tick(force,date)
            with self.runtime_state_lock:
                recovered=bool(self.runtime_error)
                self.runtime_error=None;self.runtime_retry_at=0;self.runtime_failures=0
            if recovered:self._log('状态记录恢复')
            return result
        except (OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
            # Persisted scheduling itself may be unavailable (full/offline disk).
            # Keep a process clock as a fallback, without acknowledging any debt.
            self._runtime_failure(exc)
            return dict(ok=False,last_error=self.runtime_error,process_backoff=True)

    def _tick(self,force=False,date=None):
        import time
        from datetime import datetime
        from identity import SHANGHAI
        with self.run_lock,self.store.backup_guard(automatic=True):
            status=self.status();date=date or datetime.now(SHANGHAI).date().isoformat()
            daily=status.get('daily_date')!=date
            pending=status['requested']>status['covered']
            retry_wait=not force and time.time()<status.get('next_retry_at',0)
            if retry_wait and not (status.get('failure_phase')=='mirror' and (daily or pending)):
                return dict(status,ok=False,deferred=True)
            if not daily and not pending and (not status.get('mirror_pending') or not self.store.config.get('backup_mirror_dir')):
                if self._cleanup_due(status):
                    cleanup=self.rotate_backups();return dict(self.status(),ok=True,cleanup=cleanup)
                return dict(status,ok=True,unchanged=True)
            root=Path(self.store.config['backup_dir'])
            phase='primary'
            try:
                root.mkdir(parents=True,exist_ok=True)
                path=Path(status['path']) if not daily and not pending and status.get('mirror_pending') else root/(('daily-'+date if daily else 'event')+'-'+uuid.uuid4().hex+'.db')
                if daily or pending:
                    RegistryBackup(self.store).backup_registry(path)
                    with closing(sqlite3.connect(path)) as con:
                        covered=int(con.execute("SELECT value FROM meta WHERE key='backup_requested'").fetchone()[0])
                        frozen_epoch=con.execute("SELECT value FROM meta WHERE key='backup_epoch'").fetchone()[0]
                    with self.store.transaction() as con:
                        epoch=con.execute("SELECT value FROM meta WHERE key='backup_epoch'").fetchone()[0]
                        if epoch!=status['epoch'] or frozen_epoch!=epoch:return dict(ok=False,stale=True,error='备份期间已恢复，旧任务不得回写覆盖修订',path=str(path))
                        con.execute("UPDATE meta SET value=CAST(MAX(CAST(value AS INTEGER),?) AS TEXT) WHERE key='backup_covered'",(covered,))
                    status.update(path=str(path),covered=covered,backup_sha256=hash_file(path),daily_date=date if daily else status.get('daily_date'),last_success_at=now())
                status.update(ok=True,mirror_pending=True)
                mirror=self.store.config.get('backup_mirror_dir')
                if mirror:
                    phase='mirror'
                    with self.store.backup_guard():
                        if self.status()['epoch']!=status['epoch']:return dict(ok=False,stale=True,error='镜像前已恢复，旧任务停止')
                        ledger=self._read_retention()
                        if str(path) not in ledger['mirror_jobs']:
                            ledger['mirror_jobs'][str(path)]=dict(epoch=status['epoch'],covered=status['covered'],evidence=self._evidence(path))
                            self._write_retention(ledger)
                        status['mirror_retry_paths']=list(ledger['mirror_jobs']);self._save(status,preserve_cleanup=True)
                        if retry_wait:
                            status.update(ok=False,mirror_deferred=True)
                            self._save(status,preserve_cleanup=True)
                            return self.status()
                        # Even a rejected/unavailable mirror root must leave a
                        # durable protected source before a later event arrives.
                        mirror=Path(require_isolated_path(mirror,self.store.config))
                        self._plain(mirror)
                        validate_mirror_roots(root.resolve(),mirror.resolve(),production=self.store.config['env']=='production')
                        self._copy_mirror_jobs(mirror,ledger,status)
                    status.pop('mirror_error',None)
                else:status['mirror_error']='未配置异盘备份，异盘覆盖仍有缺口'
                status.update(last_error=None,next_retry_at=0,failure_count=0,failure_phase=None)
                with self.store.backup_guard():
                    if self.status()['epoch']!=status['epoch']:return dict(ok=False,stale=True,error='清理前已恢复，旧任务停止')
                    # Publish retry/latest protection before retirement takes its
                    # own fresh status. New confirmations remain independent.
                    if not self._save(status,preserve_cleanup=True):return dict(ok=False,stale=True)
                    # New backup debt is independent of cleanup backoff. Keep
                    # the existing post-backup rotation except while a durable
                    # deletion retry is not due. Rotation saves its own fresh
                    # schedule; never overwrite it with this tick's old status.
                    if not status.get('cleanup_pending') or self._cleanup_due(status):
                        self.rotate_backups()
                    latest=self.status()
                    if latest['epoch']!=status['epoch']:return dict(ok=False,stale=True,error='备份状态写回前已恢复，保留新epoch')
                return latest
            except (OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
                failures=status.get('failure_count',0)+1
                from errors import safe_diagnostic
                error=safe_diagnostic(exc)
                status.update(ok=False,last_error=error,last_failure_at=now(),failure_count=failures,failure_phase=phase,next_retry_at=time.time()+min(3600,30*2**min(failures-1,7)))
                self._log('主备份失败' if phase=='primary' else '异盘复制失败',error)
                if phase=='mirror':status['mirror_error']=error
                self._save(status,preserve_cleanup=True);return status

    def _copy_mirror_jobs(self,mirror,ledger,status):
        mirror.mkdir(parents=True,exist_ok=True)
        for source,job in list(ledger['mirror_jobs'].items()):
            path=self._plain(source);target=self._plain(mirror/path.name)
            if path.parent!=Path(self.store.config['backup_dir']):raise ValueError('镜像重试来源越界，停止复制')
            with self.store.package_guard(path),self.store.package_guard(target):
                for e in job['evidence']['files']:
                    if e['path'] not in (str(path),str(path)+'.manifest.json') or hash_file(self._plain(e['path']))!=e['sha256']:raise ValueError('镜像重试来源变化，保留并核查')
                copy_original_objects(str(path),str(target))
                copy_verified(path,target,job['evidence']['files'][0]['sha256'])
                copy_verified(str(path)+'.manifest.json',str(target)+'.manifest.json',job['evidence']['files'][1]['sha256'])
                validate_backup_manifest(target)
                with closing(sqlite3.connect(target)) as con:Registry._validate(con)
                ledger['verified'][str(target)]=self._evidence(target,source=str(path))
                ledger['mirror_jobs'].pop(source);self._write_retention(ledger)
            if job['epoch']==status['epoch']:
                status.update(mirror_covered=max(status.get('mirror_covered',0),job['covered']),mirror_path=str(target))
            status['mirror_retry_paths']=list(ledger['mirror_jobs'])
        status['mirror_pending']=bool(ledger['mirror_jobs'])

    def rotate_backups(self):
        with self.store.backup_guard():
            epoch=self.status()['epoch']
            try:result=self._rotate_backups()
            except (OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:result=dict(deleted=[],errors=[str(exc)],category_errors={'general':[str(exc)]})
            status=self.status()
            if status['epoch']!=epoch:return result
            # Errors remain visible even when no verified deletion is pending.
            # An unreadable ledger is a diagnostic, never permission to delete.
            try:pending=bool(self._read_retention()['deleting'])
            except (OSError,ValueError,KeyError,TypeError) as exc:
                pending=False
                if str(exc) not in result['errors']:result['errors'].append(str(exc))
            import time
            completed=time.time()
            failures=status.get('cleanup_failure_count',0)+1 if pending else 0
            status.update(cleanup=result,cleanup_pending=pending,last_cleanup_at=completed,
                          cleanup_error_count=status.get('cleanup_error_count',0)+1 if result['errors'] else 0,
                          cleanup_failure_count=failures,
                          cleanup_next_retry_at=completed+min(3600,30*2**min(failures-1,7)) if pending else 0)
            for error in result['errors']:self._log('备份清理失败',error)
            self._save(status)
            return result

    @staticmethod
    def _plain(path):
        return plain_backup_path(path)

    def _read_retention(self):
        path=self._plain(self.store.path+'.backup-retention.json')
        if not path.exists():return dict(version=1,verified={},deleting={},mirror_jobs={})
        ledger=json.loads(path.read_text(encoding='utf8'))
        if ledger.get('version')!=1 or not isinstance(ledger.get('verified'),dict) or not isinstance(ledger.get('deleting'),dict):raise ValueError('备份轮换记录损坏，停止清理')
        if not isinstance(ledger.setdefault('mirror_jobs',{}),dict):raise ValueError('镜像重试记录损坏，停止清理')
        return ledger

    def _write_retention(self,ledger):
        path=self._plain(self.store.path+'.backup-retention.json');temp=path.with_name(path.name+'.tmp-'+uuid.uuid4().hex)
        try:
            with temp.open('x',encoding='utf8') as f:f.write(dumps(ledger));f.flush();os.fsync(f.fileno())
            os.replace(temp,path)
        finally:
            if temp.exists():temp.unlink()

    def _evidence(self,p,source=None):
        p=self._plain(p);manifest=self._plain(str(p)+'.manifest.json')
        files=[dict(path=str(f),sha256=hash_file(f),size=f.stat().st_size) for f in (p,manifest)]
        with closing(sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)) as con:
            external=[dict(sha256=r[0],size=r[1]) for r in con.execute('SELECT sha256,size FROM originals WHERE payload IS NULL')]
        return dict(files=files,external=external,source=source)

    def _inspect(self,p,ledger,mirror=False,primary=None):
        p=self._plain(p);manifest=self._plain(str(p)+'.manifest.json')
        if not p.is_file() or not manifest.is_file():raise ValueError('备份缺数据库或清单: '+str(p))
        evidence=ledger['verified'].get(str(p))
        unchanged=evidence and all(self._plain(e['path']).is_file() and Path(e['path']).stat().st_size==e['size'] and hash_file(e['path'])==e['sha256'] for e in evidence['files'])
        if not unchanged:
            if mirror:
                source=primary/p.name
                self._plain(source)
                self._plain(str(source)+'.manifest.json')
                if not source.is_file() or hash_file(source)!=hash_file(p) or hash_file(str(source)+'.manifest.json')!=hash_file(manifest):raise ValueError('镜像缺已确认来源或清单不一致，保留: '+str(p))
                # Legacy mirrors may acquire provenance only from a currently
                # fully verified matching primary. Never infer from file name.
                validate_backup_manifest(source)
                with closing(sqlite3.connect(source)) as con:Registry._validate(con)
            validate_backup_manifest(p)
            with closing(sqlite3.connect(p)) as con:Registry._validate(con)
            evidence=self._evidence(p,source=str(primary/p.name) if mirror else None)
            ledger['verified'][str(p)]=evidence;self._write_retention(ledger)
        for e in evidence['external']:
            obj=self._plain(original_path(p,e['sha256']))
            if not obj.is_file() or obj.stat().st_size!=e['size'] or hash_file(obj)!=e['sha256']:raise ValueError('备份原件对象损坏: '+str(obj))
        return evidence

    def _protected(self,status,mirror):
        values=set(self.store.config.get('restore_protected_backups',[]))
        values.update(p for p in (status.get('path'),status.get('mirror_path')) if p)
        values.update(self._read_retention()['mirror_jobs'])
        if mirror:
            primary=Path(self.store.config['backup_dir'])
            values.update(str(mirror/Path(p).name) for p in list(values) if Path(p).parent==primary)
        return {os.path.normcase(os.path.abspath(p)) for p in values}

    def _retire(self,p,evidence,ledger,result,mirror):
        with self.store.package_guard(p):
            return self._retire_locked(p,evidence,ledger,result,mirror)

    def _retire_locked(self,p,evidence,ledger,result,mirror):
        if os.path.normcase(str(p)) in self._protected(self.status(),mirror):return
        # Store exact verified two-file intent before the first unlink. A failed
        # second unlink is retried using hashes, never an arbitrary directory scan.
        files=evidence['files']
        if [e['path'] for e in files]!=[str(p),str(p)+'.manifest.json']:raise ValueError('删除意图范围无效')
        for e in files:
            f=self._plain(e['path'])
            if f.exists() and (not f.is_file() or f.stat().st_size!=e['size'] or hash_file(f)!=e['sha256']):raise ValueError('删除前备份已替换，保留: '+str(f))
        ledger['deleting'][str(p)]=evidence;self._write_retention(ledger)
        try:
            for e in files:
                if os.path.normcase(str(p)) in self._protected(self.status(),mirror):return
                f=self._plain(e['path'])
                # Recheck the exact target immediately before unlink, including
                # retries after a partial deletion. originals are never targets.
                if f.exists():
                    if f.stat().st_size!=e['size'] or hash_file(f)!=e['sha256']:raise ValueError('删除目标变化，保留')
                    f.unlink()
            ledger['deleting'].pop(str(p),None);ledger['verified'].pop(str(p),None)
            self._write_retention(ledger);result['deleted'].append(str(p))
        except (OSError,ValueError) as exc:result['errors'].append(str(exc))

    def _rotate_backups(self):
        import re
        status=self.status();root=self._plain(self.store.config['backup_dir']);result=dict(deleted=[],errors=[],category_errors={})
        categories=[(r'daily-\d{4}-\d{2}-\d{2}-[0-9a-f]{32}\.db',self.store.config.get('daily_backup_keep',30)),(r'event-[0-9a-f]{32}\.db',self.store.config.get('event_backup_keep',20)),(r'before-restore-[0-9a-f-]{36}\.db',self.store.config.get('safety_backup_keep',20))]
        ledger=self._read_retention();mirror=self.store.config.get('backup_mirror_dir')
        mirror=self._plain(require_isolated_path(mirror,self.store.config)) if mirror else None
        if mirror:validate_mirror_roots(root,mirror,production=self.store.config['env']=='production')
        # Establish legacy mirror provenance before a primary source is retired.
        roots=([(mirror,True)] if mirror else [])+[(root,False)]
        for folder,is_mirror in roots:
            if not folder.exists():continue
            # A failed/incomplete mirror attempt cannot trigger mirror retirement.
            if is_mirror and (status.get('mirror_pending') or ledger['mirror_jobs']):continue
            for name,evidence in list(ledger['deleting'].items()):
                p=Path(name)
                if p.parent!=folder or not any(re.fullmatch(pattern,p.name) for pattern,_ in categories):continue
                start=len(result['errors'])
                try:self._retire(p,evidence,ledger,result,mirror)
                except (OSError,ValueError) as exc:result['errors'].append(str(exc))
                index=next(i for i,(pattern,_) in enumerate(categories) if re.fullmatch(pattern,p.name))
                category=('mirror_' if is_mirror else 'primary_')+('daily','event','safety')[index]
                result['category_errors'].setdefault(category,[]).extend(result['errors'][start:])
            self._rotate_category_root(folder,is_mirror,root,mirror,categories,ledger,result)
        return result

    def _rotate_category_root(self,folder,is_mirror,primary,mirror,categories,ledger,result):
        import re,time
        for index,(pattern,keep) in enumerate(categories):
            start=len(result['errors'])
            if type(keep) is not int or keep<1:raise ValueError('备份保留数必须正整数')
            valid=[]
            for p in folder.iterdir():
                if re.fullmatch(pattern,p.name) and str(p) not in ledger['deleting']:
                    try:
                        with self.store.package_guard(p):self._inspect(p,ledger,mirror=is_mirror,primary=primary)
                        valid.append(p)
                    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:result['errors'].append(str(exc))
            valid.sort(key=lambda p:(p.stat().st_mtime,p.name),reverse=True)
            for p in valid[keep:]:
                if os.path.normcase(str(p)) in self._protected(self.status(),mirror) or time.time()-p.stat().st_mtime<86400:continue
                try:
                    self._retire(p,ledger['verified'][str(p)],ledger,result,mirror)
                except (OSError,ValueError) as exc:result['errors'].append(str(exc))
            category=('mirror_' if is_mirror else 'primary_')+('daily','event','safety')[index]
            result['category_errors'].setdefault(category,[]).extend(result['errors'][start:])

    def start(self):
        import threading
        if self.thread and self.thread.is_alive():return
        def work():
            while not self.stop_event.is_set():
                try:
                    self.tick()
                    if self.runtime_error:continue
                    from publication import Publisher
                    Publisher(self.store).cleanup_versions()
                except Exception as exc:
                    # Process status persistence can also fail (disk outage); retry next tick.
                    self._runtime_failure(exc)
                finally:
                    self.stop_event.wait(1)
        self.stop_event.clear();self.thread=threading.Thread(target=work,name='registry-auto-backup',daemon=True);self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:self.thread.join(timeout=10)
        if self.thread and self.thread.is_alive():raise RuntimeError('原件备份线程尚未停止')
