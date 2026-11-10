"""CardParser local registry. Connections are short-lived; mutations are atomic."""
from contextlib import contextmanager, closing
from datetime import datetime
import json
import os
import sqlite3
import uuid
import hashlib
import threading
from pathlib import Path
from copy import deepcopy
from decimal import Decimal

from identity import SHANGHAI
from protocol_time import protocol_time,parse_time
from runtime_config import get_config, require_isolated_path
from errors import V2BusinessError

SCHEMA_VERSION = 7
BASE_TABLES = {'meta','ledger','previews','batches','audit'}
NEW_TABLES = {'cards','card_ops','schema_migrations','publications','originals'}
LIFECYCLE_TABLES = {'card_lifecycle'}
_LOCKS = {}
_PUBLICATION_LOCKS = {}
_BACKUP_LOCKS = {}
_BACKUP_DEPTH = threading.local()
CONFLICT_MESSAGE = '工艺流程卡解析出现极端小概率问题：请联系刘亚邦'


def create_v2(con):
    con.execute('CREATE TABLE cards (sfc TEXT PRIMARY KEY, content_hash TEXT NOT NULL, body_json TEXT NOT NULL, batch_id TEXT NOT NULL, confirmed_at TEXT NOT NULL, actor TEXT NOT NULL)')
    con.execute('CREATE TABLE card_ops (card_op_id TEXT PRIMARY KEY, sfc TEXT NOT NULL REFERENCES cards(sfc), seq INTEGER NOT NULL, procedure_code TEXT NOT NULL, unit_code TEXT NOT NULL, UNIQUE(sfc,seq))')
    con.execute('CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, at TEXT NOT NULL)')
    con.execute('INSERT INTO schema_migrations VALUES (2,?)',(now(),))
    con.execute('PRAGMA user_version=2')


def create_v3(con):
    con.execute('CREATE TABLE publications (publication_id TEXT PRIMARY KEY, generation INTEGER NOT NULL UNIQUE, content_hash TEXT NOT NULL, body_json TEXT NOT NULL, state TEXT NOT NULL, error TEXT, published_at TEXT NOT NULL)')
    con.execute("INSERT INTO meta VALUES ('generation','0')")
    con.execute('INSERT INTO schema_migrations VALUES (3,?)',(now(),))
    con.execute('PRAGMA user_version=3')


def create_v4(con):
    con.execute('CREATE TABLE originals (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, original_name TEXT NOT NULL, payload BLOB NOT NULL)')
    con.execute("INSERT INTO meta VALUES ('module_version','CardParser-step05-v1')")
    con.execute('INSERT INTO schema_migrations VALUES (4,?)',(now(),))
    con.execute('PRAGMA user_version=4')


def create_v5(con):
    # One-time migration validates legacy snapshots before removing their copies.
    cards=[json.loads(r[0]) for r in con.execute('SELECT body_json FROM cards ORDER BY sfc')]
    current_hash=hashlib.sha256(dumps(cards).encode('utf-8')).hexdigest()
    con.execute("INSERT INTO meta VALUES ('catalog_revision','0')")
    con.execute("INSERT INTO meta VALUES ('confirmed_card_count',?)",(str(len(cards)),))
    for pid,raw,state,checksum in con.execute('SELECT publication_id,body_json,state,content_hash FROM publications').fetchall():
        job=json.loads(raw)
        job.update(input_revision=0 if checksum==current_hash else -1,card_count=len(job['cards']))
        if state in ('published','superseded'):job.pop('cards')
        con.execute('UPDATE publications SET body_json=? WHERE publication_id=?',(dumps(job),pid))
    publication_summary="json_object('publication_id',publication_id,'generation',generation,'state',state,'error',error,'input_revision',json_extract(body_json,'$.input_revision'))"
    con.execute("INSERT OR REPLACE INTO meta SELECT 'publication_status',"+publication_summary+" FROM publications ORDER BY generation DESC LIMIT 1")
    for event in ('INSERT','UPDATE'):
        new_summary="json_object('publication_id',NEW.publication_id,'generation',NEW.generation,'state',NEW.state,'error',NEW.error,'input_revision',json_extract(NEW.body_json,'$.input_revision'))"
        con.execute("CREATE TRIGGER publication_summary_"+event.lower()+" AFTER "+event+" ON publications WHEN NEW.generation=(SELECT MAX(generation) FROM publications) BEGIN INSERT OR REPLACE INTO meta SELECT 'publication_status',"+new_summary+"; END")
    con.execute("CREATE TRIGGER publication_summary_delete AFTER DELETE ON publications BEGIN DELETE FROM meta WHERE key='publication_status'; INSERT INTO meta SELECT 'publication_status',"+publication_summary+" FROM publications ORDER BY generation DESC LIMIT 1; END")
    for event,delta in [('INSERT',1),('DELETE',-1),('UPDATE',0)]:
        con.execute("CREATE TRIGGER catalog_"+event.lower()+" AFTER "+event+" ON cards BEGIN UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='catalog_revision'; UPDATE meta SET value=CAST(value AS INTEGER)+"+str(delta)+" WHERE key='confirmed_card_count'; END")
    summary="json_object('sfc',sfc,'task_no',json_extract(body_json,'$.task_no'),'material_code',json_extract(body_json,'$.material_code'),'drawing_no',json_extract(body_json,'$.drawing_no'),'source_location',json_extract(body_json,'$.source_location'))"
    con.execute("INSERT INTO meta SELECT 'card_summary:'||sfc,"+summary+" FROM cards")
    for event in ('INSERT','UPDATE'):
        new_summary=summary.replace('body_json','NEW.body_json').replace("'sfc',sfc","'sfc',NEW.sfc")
        con.execute("CREATE TRIGGER card_summary_"+event.lower()+" AFTER "+event+" ON cards BEGIN DELETE FROM meta WHERE key='card_summary:'||NEW.sfc; INSERT INTO meta SELECT 'card_summary:'||NEW.sfc,"+new_summary+"; END")
    con.execute("CREATE TRIGGER card_summary_delete AFTER DELETE ON cards BEGIN DELETE FROM meta WHERE key='card_summary:'||OLD.sfc; END")
    con.execute("CREATE INDEX card_summary_material ON meta(json_extract(value,'$.material_code'),json_extract(value,'$.drawing_no')) WHERE key LIKE 'card_summary:%'")
    # Batch summaries are updated in the same transaction even for recovery writes.
    for bid,raw in con.execute('SELECT batch_id,body_json FROM batches').fetchall():
        body=json.loads(raw)
        con.execute('INSERT INTO meta VALUES (?,?)',('batch_summary:'+bid,dumps(dict(card_count=len(body['cards']),generated_at=body.get('generated_at')))))
    for event in ('INSERT','UPDATE'):
        con.execute("CREATE TRIGGER batch_summary_"+event.lower()+" AFTER "+event+" ON batches BEGIN INSERT OR REPLACE INTO meta VALUES ('batch_summary:'||NEW.batch_id,json_object('card_count',json_array_length(NEW.body_json,'$.cards'),'generated_at',json_extract(NEW.body_json,'$.generated_at'))); END")
    con.execute("CREATE TRIGGER batch_summary_delete AFTER DELETE ON batches BEGIN DELETE FROM meta WHERE key='batch_summary:'||OLD.batch_id; END")
    con.execute('INSERT INTO schema_migrations VALUES (5,?)',(now(),))
    con.execute('PRAGMA user_version=5')


def now():
    return protocol_time(datetime.now(SHANGHAI).isoformat(timespec='microseconds'))


def create_v6(con):
    # Retain old BLOBs until explicit copy/hash/full-restore validation succeeds.
    con.execute('ALTER TABLE originals RENAME TO originals_v5')
    con.execute('CREATE TABLE originals (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK(size>=0), original_name TEXT NOT NULL, payload BLOB)')
    con.execute('INSERT INTO originals SELECT * FROM originals_v5')
    con.execute('DROP TABLE originals_v5')
    con.execute("INSERT OR IGNORE INTO meta VALUES ('backup_requested','0')")
    con.execute("INSERT OR IGNORE INTO meta VALUES ('backup_covered','0')")
    con.execute("INSERT OR IGNORE INTO meta VALUES ('backup_epoch',?)",(uuid.uuid4().hex,))
    con.execute('INSERT INTO schema_migrations VALUES (6,?)',(now(),))
    con.execute('PRAGMA user_version=6')


def create_v7(con):
    con.execute("CREATE TABLE card_lifecycle (sfc TEXT PRIMARY KEY REFERENCES cards(sfc), status TEXT NOT NULL CHECK(status IN ('active','revoked')), revision INTEGER NOT NULL CHECK(revision>=1), changed_at TEXT)")
    con.execute("INSERT INTO card_lifecycle SELECT sfc,'active',1,NULL FROM cards")
    con.execute("CREATE TRIGGER lifecycle_insert AFTER INSERT ON cards BEGIN INSERT INTO card_lifecycle VALUES (NEW.sfc,'active',1,NULL); END")
    con.execute("CREATE TRIGGER lifecycle_revision AFTER UPDATE ON card_lifecycle BEGIN UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='catalog_revision'; END")
    con.execute("INSERT OR IGNORE INTO meta VALUES ('catalog_schema_high_water','1')")
    con.execute('INSERT INTO schema_migrations VALUES (7,?)',(now(),))
    con.execute('PRAGMA user_version=7')


def validate_lifecycle(value):
    if not isinstance(value,dict) or set(value)!={'status','revision','changed_at'}:raise V2BusinessError('invalid_field','源卡生命周期字段不完整')
    status,revision,at=value['status'],value['revision'],value['changed_at']
    if type(revision) is not int or revision<1:raise ValueError('源卡生命周期修订无效')
    if revision==1:
        if status!='active' or at is not None:raise ValueError('初始源卡生命周期必须active/rev1/null')
    else:
        if status!='revoked' or not isinstance(at,str):raise ValueError('源卡撤销状态无效')
        at=parse_time(at).isoformat()  # Stable historical hash/comparison projection, not wire output.
    return dict(value,changed_at=at)


def lifecycle_capability(config,source_instance=None):
    consumers=config.get('catalog_v2_consumers',{})
    modules=('PlanningPanel','ReportPanel','Dashboard')
    if config.get('catalog_v2') is not True or not isinstance(consumers,dict) or not all(consumers.get(m) is True for m in modules):return False
    source_instance=source_instance or config['publisher_instance_id']
    if config.get('catalog_v2_source_instance_id')!=source_instance:return False
    targets=config.get('catalog_v2_targets',{});approval=config.get('catalog_v2_approval',{})
    if not isinstance(targets,dict) or set(targets)!=set(modules) or not isinstance(approval,dict) or set(approval)!=set(modules):return False
    try:
        uuid.UUID(source_instance)
        for module in modules:
            if not isinstance(targets[module],str):return False
            uuid.UUID(targets[module]);record=approval[module]
            if not isinstance(record,dict) or record.get('feature')!='catalog_v2' or record.get('target_instance_id')!=targets[module]:return False
            if any(not isinstance(record.get(k),str) or not record[k].strip() for k in ('confirmed_version','confirmed_by','confirmed_at','evidence')):return False
            at=datetime.fromisoformat(record['confirmed_at'])
            if at.tzinfo is None or at.utcoffset() is None:return False
            units=record.get('units');expected={'JJ'} if module=='PlanningPanel' else {'JJ','HGX','PQ','CG','ZL'}
            if not isinstance(units,list) or any(not isinstance(u,str) for u in units) or len(units)!=len(expected) or set(units)!=expected:return False
    except (ValueError,TypeError,AttributeError):return False
    return True


def original_path(database_path,checksum):
    import re
    if not isinstance(checksum,str) or not re.fullmatch('[0-9a-f]{64}',checksum):raise ValueError('原件hash无效')
    return Path(database_path).parent/'originals'/checksum


def prepare_missing_original(card,expected_sha256,*,source_instance,publication_id,actor,unknown=False,reason=None):
    """Pure step-18 preparation; no import, takeover, audit or ordinary confirmation."""
    if unknown:
        if expected_sha256 is not None or not isinstance(reason,str) or not reason.strip():raise ValueError('文件指纹未知声明必须明确原因且不得填hash')
    else:original_path('unused',expected_sha256)
    if not source_instance or not publication_id:raise ValueError('缺原件声明必须有已核对来源')
    result=deepcopy(card);result.pop('source_archive_sha256',None)
    result.update(original_status='missing',expected_original_sha256=expected_sha256,
        original_recovery=dict(source_instance=source_instance,publication_id=publication_id,actor=actor_value(actor),at=now()))
    if unknown:
        result['original_fingerprint_status']='unknown'
        result['original_recovery'].update(format_version=2,reason=reason.strip())
    return result


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def actor_value(actor):
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError('请填写本机操作人标识（不代表登录账号）')
    return actor.strip()


class Registry:
    def __init__(self, path=None):
        self.config = get_config()
        self.path = os.path.abspath(path or os.path.join(self.config['data_dir'], 'card_registry.db'))
        require_isolated_path(self.path, self.config)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.lock=_LOCKS.setdefault(os.path.normcase(os.path.realpath(self.path)),threading.RLock())
        self.publication_lock=_PUBLICATION_LOCKS.setdefault(os.path.normcase(os.path.realpath(self.path)),threading.RLock())
        with self.lock: self._upgrade_copy()
        # A pinned backup reader must coexist with short business commits. The
        # local authority uses WAL; backup/restore still reject live sidecars
        # before replacement and the IO gate keeps source connections bounded.
        with closing(sqlite3.connect(self.path,timeout=30)) as con:
            needs_wal=con.execute('PRAGMA journal_mode').fetchone()[0].lower()!='wal'
        if needs_wal:
            with self.backup_guard(),self.lock,closing(sqlite3.connect(self.path,timeout=30)) as con:
                if con.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower()!='wal':
                    raise ValueError('本地登记库无法启用WAL，不能保证并发冻结备份')
        with self.transaction() as con:
            version = con.execute('PRAGMA user_version').fetchone()[0]
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if version == 0 and not tables:
                for sql in [
                    'CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
                    'CREATE TABLE ledger (code TEXT PRIMARY KEY, row_json TEXT NOT NULL, revision INTEGER NOT NULL)',
                    'CREATE TABLE previews (preview_id TEXT PRIMARY KEY, base_revision INTEGER NOT NULL, body_json TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0)',
                    "CREATE TABLE batches (batch_id TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('draft','confirmed')), body_json TEXT NOT NULL)",
                    'CREATE TABLE audit (id INTEGER PRIMARY KEY, action TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL, detail_json TEXT NOT NULL)']:
                    con.execute(sql)
                con.execute("INSERT INTO meta VALUES ('ledger_revision','0')")
                con.execute("INSERT INTO meta VALUES ('columns',?)", (dumps(['工序代码','工序名称','备注','所属部门']),))
                con.execute('PRAGMA user_version=1')
                create_v2(con)
                create_v3(con)
                create_v4(con)
                create_v5(con)
                create_v6(con)
                create_v7(con)
            elif version != SCHEMA_VERSION or tables != BASE_TABLES | NEW_TABLES | LIFECYCLE_TABLES:
                raise ValueError('本地登记库版本或结构不支持，保留原库')
            self._validate(con)

    def _upgrade_copy(self):
        if not os.path.isfile(self.path): return
        src=sqlite3.connect(Path(self.path).as_uri()+'?mode=ro',uri=True)
        try:
            version=src.execute('PRAGMA user_version').fetchone()[0]
            if version not in (1,2,3,4,5,6): return
            tables={r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            expected=BASE_TABLES if version==1 else BASE_TABLES | (NEW_TABLES-{'publications','originals'} if version==2 else NEW_TABLES-{'originals'} if version==3 else NEW_TABLES)
            if tables != expected: raise ValueError('旧登记库结构不支持，保留原库')
            self._validate(src)
            if any(os.path.exists(self.path+s) for s in ('-wal','-shm','-journal')):
                raise ValueError('登记库有运行日志，请先停写并在线备份后在副本迁移')
            safety=self.path+('.pre-v7-' if version==6 else '.pre-v5-')+str(uuid.uuid4())+'.db'
            with closing(sqlite3.connect(safety)) as dst: src.backup(dst)
            candidate=self.path+'.migration-'+str(uuid.uuid4())+'.db'
            try:
                with closing(sqlite3.connect(candidate)) as dst:
                    with dst:
                        src.backup(dst)
                        if version==1: create_v2(dst)
                        if version<=2: create_v3(dst)
                        if version<=3:create_v4(dst)
                        if version<=4:create_v5(dst)
                        if version<=5:create_v6(dst)
                        create_v7(dst);self._validate(dst)
                src.close();src=None
                os.replace(candidate,self.path)
            finally:
                if os.path.exists(candidate): os.remove(candidate)
        finally:
            if src: src.close()

    @staticmethod
    def _validate(con):
        version=con.execute('PRAGMA user_version').fetchone()[0]
        expected=BASE_TABLES if version==1 else BASE_TABLES | (NEW_TABLES-{'publications','originals'} if version==2 else NEW_TABLES-{'originals'} if version==3 else NEW_TABLES) | (LIFECYCLE_TABLES if version>=7 else set())
        tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if version not in (1,2,3,4,5,6,7) or tables!=expected: raise ValueError('本地登记库版本或结构不支持，保留原库')
        if con.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('登记库完整性检查失败')
        int(con.execute("SELECT value FROM meta WHERE key='ledger_revision'").fetchone()[0])
        json.loads(con.execute("SELECT value FROM meta WHERE key='columns'").fetchone()[0])
        for table in ['ledger','previews','batches','audit']:
            column = {'ledger':'row_json','previews':'body_json','batches':'body_json','audit':'detail_json'}[table]
            for row in con.execute('SELECT '+column+' FROM '+table): json.loads(row[0])
        if version>=2:
            history=[r[0] for r in con.execute('SELECT version FROM schema_migrations ORDER BY version')]
            if history!=list(range(2,version+1)):raise ValueError('登记库迁移历史不完整或版本不支持')
            from identity import card_fingerprint
            from exchange_v1 import make_card_op_id, validate_card_projection
            expected_ops=[]
            for sfc,content_hash,body in con.execute('SELECT sfc,content_hash,body_json FROM cards'):
                card=json.loads(body)
                validate_card_projection(card)
                if card['sfc']!=sfc or card['content_hash']!=content_hash or card_fingerprint(card)!=content_hash: raise ValueError('累计卡内容校验失败')
                for op in card['operations']:
                    if op['card_op_id']!=make_card_op_id(sfc,op['seq'],op['procedure_code']): raise ValueError('累计工序身份校验失败')
                    expected_ops.append((op['card_op_id'],sfc,op['seq'],op['procedure_code'],op['unit_code']))
            if sorted(expected_ops)!=sorted(tuple(r) for r in con.execute('SELECT * FROM card_ops')): raise ValueError('累计工序关联校验失败')
        if version>=3:
            generation=int(con.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0])
            for pid,gen,content_hash,body,state in con.execute('SELECT publication_id,generation,content_hash,body_json,state FROM publications'):
                job=json.loads(body)
                if state not in ('pending','failed','published','superseded'):raise ValueError('分发历史状态无效')
                if pid!=job['publication_id'] or gen!=job['generation'] or gen>generation: raise ValueError('分发历史校验失败')
                if state in ('pending','failed') and (not isinstance(job.get('cards'),list) or not job['cards']):raise ValueError('待发布冻结输入缺失，保留原库')
                if 'cards' in job:
                    if hashlib.sha256(dumps(job['cards']).encode('utf-8')).hexdigest()!=content_hash:raise ValueError('分发历史校验失败')
                    if version>=5 and job.get('card_count')!=len(job['cards']):raise ValueError('分发输入计数不一致')
                elif version<5 or type(job.get('input_revision')) is not int or type(job.get('card_count')) is not int or len(content_hash)!=64:
                    raise ValueError('分发摘要校验失败')
        if version>=4:
            module=con.execute("SELECT value FROM meta WHERE key='module_version'").fetchone()
            if not module or module[0]!='CardParser-step05-v1':raise ValueError('登记库模块版本不支持')
            available=set()
            for rowid,checksum,size,length in con.execute('SELECT rowid,sha256,size,length(payload) FROM originals'):
                digest=hashlib.sha256()
                if length is None:
                    if version<6:raise ValueError('旧版原件BLOB缺失')
                    database_path=con.execute('PRAGMA database_list').fetchone()[2]
                    path=original_path(database_path,checksum)
                    if not path.is_file() or path.is_symlink():raise ValueError('原件归档文件缺失')
                    length=path.stat().st_size
                    with path.open('rb') as stream:
                        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
                else:
                    with con.blobopen('originals','payload',rowid,readonly=True) as blob:
                        for block in iter(lambda:blob.read(1024*1024),b''):digest.update(block)
                if size!=length or digest.hexdigest()!=checksum: raise ValueError('原件归档哈希校验失败')
                available.add(checksum)
            for table in ('batches','cards'):
                for raw in con.execute('SELECT body_json FROM '+table):
                    body=json.loads(raw[0])
                    references=[r['sha256'] for r in body.get('original_sources',[])]
                    referenced_cards=body.get('cards',[])+body.get('conflicts',[]) if table=='batches' else [body]
                    for card in referenced_cards:
                        if card.get('original_status')=='missing':
                            if version<6 or card.get('source_archive_sha256') or not isinstance(card.get('original_recovery'),dict):raise ValueError('缺原件声明无效或有悬空引用')
                            if card.get('original_fingerprint_status')=='unknown':
                                evidence=card['original_recovery']
                                if (card.get('expected_original_sha256','absent') is not None or evidence.get('format_version')!=2
                                        or not isinstance(evidence.get('reason'),str) or not evidence['reason'].strip()):raise ValueError('未知原件指纹声明无效')
                            else:original_path('unused',card.get('expected_original_sha256'))
                            provenance=card['original_recovery']
                            if not all(isinstance(provenance.get(k),str) and provenance[k] for k in ('source_instance','publication_id','actor','at')):raise ValueError('缺原件声明缺少溯源')
                        elif card.get('original_status') not in (None,'available'):raise ValueError('原件状态不支持')
                    references.extend(c['source_archive_sha256'] for c in referenced_cards if c.get('source_archive_sha256'))
                    if any(ref not in available for ref in references):raise ValueError('原件归档引用缺失，保留原库')
        if version>=5:
            Registry.catalog_revision(con)
            if int(con.execute("SELECT value FROM meta WHERE key='confirmed_card_count'").fetchone()[0])!=con.execute('SELECT count(*) FROM cards').fetchone()[0]:raise ValueError('累计摘要计数不一致')
            triggers={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            if not {'catalog_insert','catalog_update','catalog_delete','card_summary_insert','card_summary_update','card_summary_delete','batch_summary_insert','batch_summary_update','batch_summary_delete','publication_summary_insert','publication_summary_update','publication_summary_delete'}<=triggers:raise ValueError('累计摘要维护结构缺失')
        if version>=6:
            columns=list(con.execute('PRAGMA table_info(originals)'))
            if [(r[1],r[2]) for r in columns]!=[('sha256','TEXT'),('size','INTEGER'),('original_name','TEXT'),('payload','BLOB')] or columns[3][3]!=0:raise ValueError('原件结构不支持')
            meta=dict(con.execute("SELECT key,value FROM meta WHERE key IN ('backup_epoch','backup_requested','backup_covered')"))
            if set(meta)!={'backup_epoch','backup_requested','backup_covered'} or len(meta['backup_epoch'])!=32:raise ValueError('备份债务结构缺失')
            requested=int(meta['backup_requested']);covered=int(meta['backup_covered'])
            if requested<0 or covered<0 or covered>requested:raise ValueError('备份覆盖修订无效')
        if version>=7:
            if {r[0] for r in con.execute('SELECT sfc FROM cards')}!={r[0] for r in con.execute('SELECT sfc FROM card_lifecycle')}:raise ValueError('源卡生命周期关联不完整')
            for status,revision,at in con.execute('SELECT status,revision,changed_at FROM card_lifecycle'):validate_lifecycle(dict(status=status,revision=revision,changed_at=at))
            if not {'lifecycle_insert','lifecycle_revision'}<=triggers:raise ValueError('源卡生命周期维护结构缺失')
            high=con.execute("SELECT value FROM meta WHERE key='catalog_schema_high_water'").fetchone()
            if not high or high[0] not in ('1','2'):raise ValueError('源卡协议高水位无效')

    @staticmethod
    def catalog_revision(con):
        revision=int(con.execute("SELECT value FROM meta WHERE key='catalog_revision'").fetchone()[0])
        if revision<0:raise ValueError('累计修订无效')
        return revision

    @staticmethod
    def classify(con, batch):
        for c in batch['cards']:
            c.pop('registry_status',None)
            old=con.execute('SELECT content_hash,status FROM cards JOIN card_lifecycle USING(sfc) WHERE sfc=?',(c['sfc'],)).fetchone()
            if old and c.get('status')=='candidate' and c.get('content_hash'):
                c['registry_status']=('revoked' if old[1]=='revoked' else 'duplicate') if c['content_hash']==old[0] else 'conflict'

    def catalog(self):
        with self.transaction() as con:
            return [dict(json.loads(r[0]),lifecycle=dict(status=r[1],revision=r[2],changed_at=r[3])) for r in con.execute('SELECT body_json,status,revision,changed_at FROM cards JOIN card_lifecycle USING(sfc) ORDER BY sfc')]

    @staticmethod
    def needs_check(con):
        row=con.execute("SELECT value FROM meta WHERE key='publication_needs_check'").fetchone()
        return bool(row and row[0]=='1')

    @staticmethod
    def require_ready(con):
        if Registry.needs_check(con):raise V2BusinessError('needs_check','恢复后待核查，须完成受控接管才能确认、撤销或普通发布')

    def lifecycle_gate(self,con):
        source=con.execute("SELECT value FROM meta WHERE key='publisher_instance_id'").fetchone()
        instance=source[0] if source else self.config['publisher_instance_id']
        if self.config.get('catalog_v2') is True:
            try:uuid.UUID(instance)
            except (ValueError,TypeError,AttributeError):return False,'既有来源实例不是UUID，须受控核查迁移后才能启用V2；当前保持V1'
        enabled=lifecycle_capability(self.config,instance)
        return enabled,None if enabled else '尚未完整确认三个消费者实例、版本及部署证据，V2源卡撤销未启用'

    def preview_revoke(self,sfc):
        from publication import Publisher
        with self.transaction() as con:
            row=con.execute('SELECT body_json,status,revision,changed_at FROM cards JOIN card_lifecycle USING(sfc) WHERE sfc=?',(sfc,)).fetchone()
            if not row:raise ValueError('未找到本地已确认SFC')
            card=dict(json.loads(row[0]),lifecycle=dict(status=row[1],revision=row[2],changed_at=row[3]))
            check=self.needs_check(con);enabled,gate_error=self.lifecycle_gate(con)
        return dict(card=card,expected_revision=row[2],needs_check=check,capability_enabled=enabled,gate_error=gate_error,can_revoke=enabled and not check and row[1]=='active',publication=Publisher(self).status(),
            impact_notice='仅显示本地登记和发布状态；排产、报工影响须在各模块手动刷新后核查。')

    def revoke_card(self,sfc,confirmation_sfc,reason,actor,expected_revision):
        actor=actor_value(actor)
        if not isinstance(sfc,str) or not sfc or confirmation_sfc!=sfc:raise ValueError('请精确重新输入所预览的SFC')
        if not isinstance(reason,str) or not reason.strip():raise ValueError('撤销原因不能为空')
        if type(expected_revision) is not int or expected_revision<1:raise ValueError('撤销修订无效，请重新预览')
        with self.transaction() as con:
            self.require_ready(con)
            enabled,gate_error=self.lifecycle_gate(con)
            if not enabled:raise V2BusinessError('capability_required',gate_error)
            row=con.execute('SELECT status,revision,changed_at FROM card_lifecycle WHERE sfc=?',(sfc,)).fetchone()
            if not row:raise ValueError('未找到本地已确认SFC')
            before=dict(status=row[0],revision=row[1],changed_at=row[2])
            if row[0]!='active':raise V2BusinessError('invalid_action','该SFC已撤销，不提供普通恢复或重复撤销',dict(sfc=sfc))
            if row[1]!=expected_revision:raise V2BusinessError('lifecycle_conflict','源卡状态已变化，请重新预览',dict(sfc=sfc,expected_revision=expected_revision,current_revision=row[1]))
            after=validate_lifecycle(dict(status='revoked',revision=row[1]+1,changed_at=now()))
            con.execute('UPDATE card_lifecycle SET status=?,revision=?,changed_at=? WHERE sfc=?',(after['status'],after['revision'],after['changed_at'],sfc))
            source=con.execute("SELECT value FROM meta WHERE key='publisher_instance_id'").fetchone()
            result=dict(sfc=sfc,before=before,after=after,reason=reason.strip(),publisher_instance_id=source[0] if source else self.config['publisher_instance_id'],local_state='saved',shared_state='pending')
            self.record(con,'card_revoked',actor,result)
            return dict(result,message='源卡撤销本地已保存，等待共享发布')

    @staticmethod
    def material_warnings(con,batch):
        from exchange_v1 import normalize_key
        incoming=[c for c in batch['cards'] if c.get('status')=='candidate' and not c.get('isolated')]
        warnings=[]
        for card in incoming:
            existing=[json.loads(r[0]) for r in con.execute("SELECT value FROM meta WHERE key LIKE 'card_summary:%' AND json_extract(value,'$.material_code')=? AND json_extract(value,'$.drawing_no')!=? AND json_extract(value,'$.sfc')!=?",(normalize_key(card.get('material_code','')),normalize_key(card.get('drawing_no','')),card['sfc']))]
            for old in existing+incoming:
                if old['sfc']==card['sfc']:continue
                if normalize_key(old.get('material_code',''))!=normalize_key(card.get('material_code','')):continue
                if normalize_key(old.get('drawing_no',''))==normalize_key(card.get('drawing_no','')):continue
                fields=('sfc','task_no','material_code','drawing_no','source_location')
                warnings.append(dict(card={k:card.get(k) for k in fields},other={k:old.get(k) for k in fields},
                                     reason='同物料代码图号不同，请核查原卡；确认后各卡图号分别保留'))
        return warnings

    def confirm_batch(self,batch_id,actor):
        from drafts import Drafts
        from identity import card_fingerprint, canonical_quantity
        from exchange_v1 import make_card_op_id
        actor=actor_value(actor)
        with self.transaction() as con:
            self.require_ready(con)
            batch=Drafts._load(con,batch_id)
            state=con.execute('SELECT state FROM batches WHERE batch_id=?',(batch_id,)).fetchone()[0]
            if state=='draft' and Drafts._discarded(con,batch_id): raise ValueError('该批次已作废，不能确认')
            if state=='confirmed':
                if 'confirmation' not in batch: raise ValueError('历史批次缺少累计确认记录，请核查')
                return batch['confirmation']
            Drafts._validate_batch(batch)
            self.classify(con,batch)
            review=Drafts(self)._review(con,batch_id,batch)
            # 已登记重复/冲突只使用旧基准；冲突可隔离，不阻断其他有效卡。
            if not review['can_publish']: raise ValueError('整批检查未通过，请补齐全部部门并处理解析异常及重新检查')
            new=skipped=conflicts=revoked=0;excluded=deepcopy(batch.get('isolated_errors',[]));at=now()
            for c in batch['cards']:
                status=c.get('registry_status')
                if status=='duplicate': skipped+=1;continue
                if status=='revoked':skipped+=1;revoked+=1;continue
                if status=='conflict':
                    conflicts+=1;excluded.append(dict(sfc=c['sfc'],source_location=c.get('source_location'),reason=CONFLICT_MESSAGE));continue
                if c.get('isolated'): continue
                if con.execute('SELECT 1 FROM cards WHERE sfc=? AND content_hash=?',(c['sfc'],c['content_hash'])).fetchone():
                    skipped+=1;continue
                if c['content_hash']!=card_fingerprint(c): raise ValueError('卡面内容指纹不一致，请重新解析')
                if Decimal(canonical_quantity(c['quantity'])) % 1: raise ValueError('本期登记仅支持整数卡数量，请核查，不能截断')
                seen=set()
                for op in c['operations']:
                    code=op['procedure_code'];seq=op['seq']
                    if code in seen or op['card_op_id']!=make_card_op_id(c['sfc'],seq,code): raise ValueError('工序身份或重复代码无效，请重新解析')
                    if op.get('qr_business_payload')!={'productionOrderCode':c['sfc'],'workingProcedureCode':code}: raise ValueError('二维码归属不一致')
                    if op.get('assignment_source') not in ('ledger','manual'): raise ValueError('工序缺少确认分配来源')
                    if type(op.get('ledger_revision')) is not int or op['ledger_revision']<0:
                        raise ValueError('工序确认台账版本无效')
                    seen.add(code)
                frozen=deepcopy(c);frozen.update(confirmed_at=at,confirmation_actor=actor)
                con.execute('INSERT INTO cards VALUES (?,?,?,?,?,?)',(c['sfc'],c['content_hash'],dumps(frozen),batch_id,at,actor))
                for op in c['operations']:
                    con.execute('INSERT INTO card_ops VALUES (?,?,?,?,?)',(op['card_op_id'],c['sfc'],op['seq'],op['procedure_code'],op['unit_code']))
                new+=1
            result=dict(batch_id=batch_id,new_cards=new,skipped_cards=skipped,conflict_cards=conflicts,
                        material_warnings=review['material_warnings'],
                        excluded=excluded,local_state='confirmed',shared_state='pending',confirmed_at=at,
                        revoked_cards=revoked,message=CONFLICT_MESSAGE if conflicts or batch.get('conflicts') else '该SFC已撤销，不能通过重复导入恢复' if revoked else '本地确认成功，等待共享发布')
            batch['confirmation']=result;batch['confirmed_review']=review
            Drafts._save(con,batch)
            con.execute("UPDATE batches SET state='confirmed' WHERE batch_id=?",(batch_id,))
            Registry.record(con,'batch_confirmed',actor,result)
            return result

    @contextmanager
    def publication_guard(self):
        # File lock extends the per-registry mutex to CLI and HTTP processes.
        with self.publication_lock:
            path=require_isolated_path(self.path+'.publication.lock',self.config)
            with open(path,'a+b') as stream:
                stream.seek(0,os.SEEK_END)
                if stream.tell()==0:stream.write(b'0');stream.flush()
                stream.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(),msvcrt.LK_LOCK,1)
                else:
                    import fcntl
                    fcntl.flock(stream,fcntl.LOCK_EX)
                try:yield
                finally:
                    stream.seek(0)
                    if os.name=='nt':msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
                    else:fcntl.flock(stream,fcntl.LOCK_UN)

    @contextmanager
    def backup_guard(self, automatic=False, package=False):
        """Backup IO/retirement gate, separate from publication and business gates.

        Automatic scheduling has its own gate so restoration can change epoch
        while a frozen package is being validated. Reentrant across instances.
        """
        import time
        kind='package-use' if package else ('automatic-backup' if automatic else 'backup')
        key=os.path.normcase(os.path.realpath(self.path))+'.'+kind
        mutex=_BACKUP_LOCKS.setdefault(key,threading.RLock())
        with mutex:
            depths=getattr(_BACKUP_DEPTH,'depths',None)
            if depths is None:depths={};_BACKUP_DEPTH.depths=depths
            if depths.get(key,0):
                depths[key]+=1
                try:yield
                finally:depths[key]-=1
                return
            path=require_isolated_path(self.path+'.'+kind+'.lock',self.config)
            from backup import plain_backup_path
            plain_backup_path(path)
            with open(path,'a+b') as stream:
                stream.seek(0,os.SEEK_END)
                if stream.tell()==0:stream.write(b'0');stream.flush()
                stream.seek(0)
                if os.name=='nt':
                    import msvcrt
                    while True:
                        try:msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1);break
                        except OSError:time.sleep(.02)
                else:
                    import fcntl
                    fcntl.flock(stream,fcntl.LOCK_EX)
                depths[key]=1
                try:yield
                finally:
                    depths.pop(key,None);stream.seek(0)
                    if os.name=='nt':msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
                    else:fcntl.flock(stream,fcntl.LOCK_UN)

    @contextmanager
    def package_guard(self,path):
        proxy=object.__new__(Registry);proxy.path=str(path);proxy.config=self.config
        with proxy.backup_guard(package=True):yield

    @contextmanager
    def transaction(self):
        with self.lock:
            con = sqlite3.connect(self.path, timeout=30)
            con.row_factory = sqlite3.Row
            try:
                con.execute('BEGIN IMMEDIATE')
                yield con
                con.commit()
            except BaseException:
                con.rollback()
                raise
            finally:
                con.close()

    def prepare_archive_inputs(self,paths):
        """Copy/hash immutable objects without a business transaction."""
        originals=[]
        for path in dict.fromkeys(str(p) for p in paths):
            path=require_isolated_path(path,self.config)
            from backup import hash_file,copy_verified
            checksum=hash_file(path);size=os.path.getsize(path)
            copy_verified(path,original_path(self.path,checksum),checksum)
            originals.append(dict(file=path,sha256=checksum,size=size))
        return originals

    def archive_inputs(self,paths,display_names=None):
        originals=self.prepare_archive_inputs(paths)
        with self.transaction() as con:
            for item in originals:
                con.execute('INSERT OR IGNORE INTO originals VALUES (?,?,?,NULL)',(item['sha256'],item['size'],(display_names or {}).get(item['file'],os.path.basename(item['file']))))
        return originals

    @staticmethod
    def revision(con):
        return int(con.execute("SELECT value FROM meta WHERE key='ledger_revision'").fetchone()[0])

    @staticmethod
    def check_revision(con, expected):
        if isinstance(expected, bool) or not isinstance(expected, int) or expected != Registry.revision(con):
            raise ValueError('台账已变化，请刷新并重新检查后保存')

    @staticmethod
    def record(con, action, actor, detail):
        con.execute('INSERT INTO audit(action,actor,at,detail_json) VALUES (?,?,?,?)',
                    (action, actor_value(actor), now(), dumps(detail)))
        if action in ('batch_confirmed','card_revoked','controlled_takeover','source_takeover','original_attached'):
            con.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='backup_requested'")

    def audit(self):
        with self.transaction() as con:
            return [dict(r) for r in con.execute('SELECT * FROM audit ORDER BY id')]

    def backup(self, path):
        path = require_isolated_path(str(path), self.config)
        if os.path.exists(path): raise ValueError('备份目标必须是新文件')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        target = sqlite3.connect(path)
        try:
            # Restoration cannot replace the source while online backup has it
            # open. Only the frozen DB decides which immutable objects to copy.
            with self.backup_guard():
                source=sqlite3.connect(self.path)
                try:
                    # Pin one WAL read view before page copying. Otherwise each
                    # confirmation can restart SQLite's incremental backup and
                    # postpone the freeze indefinitely under sustained writes.
                    source.execute('BEGIN')
                    source.execute("SELECT value FROM meta WHERE key='backup_epoch'").fetchone()
                    source.backup(target,pages=256)
                finally:source.close()
            # Packages stay single-file rollback-journal databases. A live WAL
            # authority's header must not make read-only legacy migration create
            # its own sidecars or require WAL files alongside this frozen DB.
            target.execute('PRAGMA journal_mode=DELETE')
            for checksum, in target.execute('SELECT sha256 FROM originals WHERE payload IS NULL'):
                from backup import copy_verified
                source_object=original_path(self.path,checksum)
                if not source_object.is_file() or source_object.is_symlink():raise ValueError('原件归档文件缺失')
                copy_verified(source_object,original_path(path,checksum),checksum)
            self._validate(target)
            from backup import hash_file
            objects=[dict(sha256=r[0],size=r[1]) for r in target.execute('SELECT sha256,size FROM originals ORDER BY sha256')]
            missing=[dict(sfc=json.loads(r[0])['sfc'],expected_sha256=json.loads(r[0])['expected_original_sha256']) for r in target.execute('SELECT body_json FROM cards ORDER BY sfc') if json.loads(r[0]).get('original_status')=='missing']
            Path(path+'.manifest.json').write_text(dumps(dict(sha256=hash_file(path),originals=objects,missing_originals=missing,originals_complete=not bool(missing))),encoding='utf8')
        finally:
            target.close()
        return {'path':path,'schema_version':SCHEMA_VERSION}

    @classmethod
    def restore_copy(cls, source, target):
        # Also protect direct restore_copy callers that don't use the maintenance
        # restore entry. Retirement takes this same package-use gate.
        proxy=object.__new__(cls);proxy.config=get_config()
        with proxy.package_guard(require_isolated_path(str(source),proxy.config)):
            return cls._restore_copy(source,target)

    @classmethod
    def _restore_copy(cls, source, target):
        config = get_config()
        source = require_isolated_path(str(source), config)
        target = require_isolated_path(str(target), config)
        if not os.path.isfile(source) or os.path.exists(target):
            raise ValueError('只允许恢复到不存在的隔离目标文件')
        from pathlib import Path
        src = sqlite3.connect(Path(source).as_uri()+'?mode=ro', uri=True)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        dst = None
        try:
            if src.execute('PRAGMA user_version').fetchone()[0] not in (1,2,3,4,5,6,SCHEMA_VERSION):
                raise ValueError('备份版本不支持')
            cls._validate(src)
            from backup import copy_original_objects,validate_backup_manifest
            validate_backup_manifest(source)
            copy_original_objects(source,target)
            dst = sqlite3.connect(target); src.backup(dst)
            dst.execute('PRAGMA journal_mode=DELETE');dst.close();dst = None
            recovered=cls(target)
            recovered.restored_copy=True
            return recovered
        except BaseException:
            if dst: dst.close()
            if os.path.exists(target): os.remove(target)
            raise
        finally:
            src.close()
