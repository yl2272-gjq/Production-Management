"""Self-contained recovery packages, business validation and reversible stopped-write activation."""
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing, ExitStack
from decimal import Decimal
from pathlib import Path
from uuid import uuid4, UUID

from backend import database, auth
from backend.exchange_v1 import make_card_op_id
from backend.runtime_config import get_config, require_isolated_path
from backend.services import publication
from backend.protocol_time import parse_time

DATA_SCHEMA_VERSION = 9
MODULE_VERSION = 'ReportPanel-remediation17-v1'


def _json(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def _table_summary(conn):
    result={}
    for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        if not name.replace('_','').isalnum(): raise ValueError('无效数据库表名')
        rows=[list(r) for r in conn.execute('SELECT * FROM "'+name+'"')]
        encoded=sorted(_json([{'blob':v.hex()} if isinstance(v,bytes) else v for v in row]) for row in rows)
        result[name]=dict(count=len(rows),sha256=hashlib.sha256('\n'.join(encoded).encode('utf-8')).hexdigest())
    return result


def _first_article_records(qc, mappings, accounts):
    """Old packages have no such table; new events retain their own identity/revision."""
    exists = qc.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='first_article_checks'").fetchone()
    if not exists:
        if qc.execute('SELECT 1 FROM schema_migrations WHERE version=9').fetchone():
            raise ValueError('首件检验表缺失')
        return {}
    cards = {m['card_op_id']: m for m in mappings.values() if m['source_kind'] == 'card'}
    records = {r['record_uid']: dict(r) for r in qc.execute('SELECT * FROM first_article_checks')}
    for uid, row in records.items():
        UUID(uid)
        mapping = cards.get(row['card_op_id'])
        if (not mapping or row['unit_code'] != mapping['unit_code'] or row['unit_code'] not in auth.UNITS
                or row['account_id'] not in accounts or not row['username'] or not row['team_id']
                or not row['checked_at'] or row['result'] not in ('pass', 'fail')
                or not isinstance(row['note'], str) or len(row['note']) > 200
                or row['result'] == 'fail' and not row['note'].strip()
                or row['voided'] not in (0, 1) or row['revision'] != (2 if row['voided'] else 1)):
            raise ValueError('首件检验身份/结果/版本关联错误')
        if row['voided'] and (not row['void_reason'] or not row['void_reason'].strip()
                or len(row['void_reason']) > 1000 or row['voided_by_account_id'] not in accounts
                or not row['voided_by'] or not row['voided_at']):
            raise ValueError('首件作废信息不完整')
    return records


def _validate_first_article_receipt(owner, payload, result, records, accounts):
    uid = result.get('record_uid')
    row = records.get(uid)
    action = payload['action']
    if (owner != 'qc' or row is None or result.get('record_id') != 'first_article:'+uid
            or not result.get('ok') or not result.get('saved') or payload.get('account_id') not in accounts
            or type(result.get('revision')) is not int or result['revision'] > row['revision']):
        raise ValueError('首件回执与记录/身份不一致')
    snapshot = result.get('first_article')
    if (not isinstance(snapshot, dict) or type(snapshot.get('required')) is not bool
            or snapshot.get('state') not in ('none', 'passed', 'failed')
            or not isinstance(snapshot.get('note'), str) or len(snapshot['note']) > 200):
        raise ValueError('首件回执状态格式无效')
    # Optional metadata was absent in older receipts. Validate format only;
    # a historical fallback may describe another (now voided) decision.
    if 'record_uid' in snapshot:
        if snapshot['state'] == 'none':
            if snapshot['record_uid'] is not None:
                raise ValueError('未检验首件回执记录格式无效')
        elif not isinstance(snapshot['record_uid'], str):
            raise ValueError('首件回执记录格式无效')
        else:
            UUID(snapshot['record_uid'])
    if 'team_id' in snapshot:
        if snapshot['state'] == 'none':
            if snapshot['team_id'] is not None:
                raise ValueError('未检验首件回执班组格式无效')
        elif not isinstance(snapshot['team_id'], str) or not snapshot['team_id'].strip():
            raise ValueError('首件回执班组格式无效')
    if snapshot['state'] == 'none':
        if snapshot.get('checked_at') is not None or snapshot.get('username') is not None or snapshot['note']:
            raise ValueError('未检验首件回执包含判定信息')
    elif (not isinstance(snapshot.get('checked_at'), str) or not snapshot['checked_at']
            or not isinstance(snapshot.get('username'), str) or not snapshot['username']
            or snapshot['state'] == 'failed' and not snapshot['note'].strip()):
        raise ValueError('首件回执判定信息不完整')
    if action == 'first_article':
        if (result['revision'] != 1 or payload.get('card_op_id') != row['card_op_id']
                or payload.get('unit_code') != row['unit_code'] or payload.get('mode') != 'quality'
                or payload.get('team_id') != row['team_id'] or payload.get('account_id') != row['account_id']
                or payload.get('result') != row['result'] or payload.get('note') != row['note']):
            raise ValueError('首件判定回执载荷不一致')
        # A clock rollback can leave an older fail as the latest timestamp;
        # receipt metadata is a historical status snapshot, not necessarily this row.
        if snapshot['state'] != ('passed' if row['result'] == 'pass' else 'failed'):
            raise ValueError('首件判定回执状态与原判定不一致')
    elif (result['revision'] != 2 or not row['voided'] or payload.get('record_uid') != uid
            or payload.get('reason') != row['void_reason']
            or payload.get('account_id') != row['voided_by_account_id']):
        raise ValueError('首件作废回执载荷不一致')


def validate_databases(report_path,qc_path,check_relations=True):
    """Compare full table fingerprints AND validate mappings, quantities, receipts and audit chains."""
    with closing(publication.readonly(report_path)) as report, closing(publication.readonly(qc_path)) as qc:
        for conn in (report,qc):
            if conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise ValueError('数据库完整性检查失败')
        summaries={'report':_table_summary(report),'qc':_table_summary(qc)}
        if not check_relations: return dict(tables=summaries)
        mappings={r['id']:dict(r) for r in report.execute('SELECT * FROM op_mapping')}
        accounts={r['id']:dict(r) for r in report.execute('SELECT * FROM accounts')}
        sources={r['unit_code']:json.loads(r['status_json']) for r in report.execute('SELECT * FROM task_sources')}
        if report.execute("SELECT 1 FROM sqlite_master WHERE name='channel_coverage'").fetchone():
            known={(r['unit_code'],r['card_op_id']) for r in mappings.values() if r['source_kind']=='card'}
            for row in report.execute('SELECT * FROM channel_coverage'):
                channels=('direct',) if row['unit_code'] in ('CG','ZL') else ('production','quality')
                if (row['unit_code'],row['card_op_id']) not in known or row['channel'] not in channels or not row['evidence'] or not row['covered_at']:raise ValueError('权威覆盖证据/引用不完整')
                stamp=parse_time(row['covered_at'])
                if stamp.tzinfo is None:raise ValueError('权威覆盖时间无时区')
            for row in report.execute('SELECT * FROM ChannelState'):
                channels=('direct',) if row['unit_code'] in ('CG','ZL') else ('production','quality')
                if row['unit_code'] not in publication.UNITS or row['channel'] not in channels or row['enabled'] not in (0,1):raise ValueError('权威通道状态无效')
        for account in accounts.values():
            auth.validate_scopes(json.loads(account['scopes_json']),account['role'])
            if not account['pwd_hash'] or account['enabled'] not in (0,1): raise ValueError('账号权限或身份不完整')
        documents={}
        has_documents=report.execute("SELECT 1 FROM sqlite_master WHERE name='source_cards' AND type='table'").fetchone()
        if has_documents:
            for row in report.execute('SELECT * FROM source_cards'):
                if hashlib.sha256(row['body_json'].encode('utf-8')).hexdigest()!=row['card_id']: raise ValueError('卡原文指纹不一致')
                card=json.loads(row['body_json'])
                if card['sfc']!=row['sfc']: raise ValueError('卡原文身份不一致')
                route={op['card_op_id']:op for op in card['operations']}
                if len(route)!=len(card['operations']): raise ValueError('原卡路线工序身份重复')
                documents[row['card_id']]=(card,route)
        for m in mappings.values():
            if m['source_kind']!='card': continue
            if has_documents:
                if m.get('source_card_id') not in documents or m['source_card_json'] is not None: raise ValueError('卡原文引用缺失/重复')
                card,route=documents[m['source_card_id']]
            else:
                card=json.loads(m['source_card_json']);route={op['card_op_id']:op for op in card['operations']}
                if len(route)!=len(card['operations']): raise ValueError('原卡路线工序身份重复')
            op=route.get(m['card_op_id'])
            if not op: raise ValueError('卡工序与原卡路线不一致')
            if (m['card_op_id']!=make_card_op_id(card['sfc'],op['seq'],op['procedure_code'])
                    or op['unit_code']!=m['unit_code'] or card['sfc']!=m['production_order_code']
                    or op['procedure_code']!=m['working_procedure_code']
                    or Decimal(card['quantity'])!=Decimal(m['quantity_text'])
                    or not Decimal(m['quantity_text']).is_finite() or Decimal(m['quantity_text'])<=0):
                raise ValueError('卡身份/归属/数量不一致')
            if m['qty'] is not None and Decimal(m['quantity_text'])!=m['qty']: raise ValueError('卡数量被截断')
            if not sources.get(m['unit_code'],{}).get('version'): raise ValueError('卡任务来源版本缺失')
        first_articles = _first_article_records(qc, mappings, accounts)
        effective={}; per_op={}; record_count={}; audit_count={}; receipt_count={}
        from backend.services.corrections import public_record
        for owner,conn,table in (('report',report,'operation_reports'),('qc',qc,'qc_reports')):
            records={r['record_uid']:dict(r) for r in conn.execute('SELECT * FROM '+table)}
            record_count[owner]=len(records)
            for uid,r in records.items():
                UUID(uid)
                if r['revision']<1 or r['voided'] not in (0,1): raise ValueError('记录版本或撤销状态无效')
                m=mappings.get(r['mapping_id'])
                if not m: raise ValueError('报工/检验映射关联缺失')
                if not r['card_op_id']: continue  # historical fixtures stay out of official totals
                unit=r['unit_code'];channel=r['mode']
                allowed=('direct',) if unit in ('CG','ZL') else ('production','quality')
                if (r['card_op_id']!=m['card_op_id'] or unit!=m['unit_code'] or channel not in allowed
                    or (owner=='qc')!=(channel=='quality') or r['account_id'] not in accounts):
                    raise ValueError('登记身份/归属/通道关联错误')
                values=dict(production_qty=r['quantity'] if channel=='production' else 0,
                    qualified_qty=r['qualified_qty'] if channel!='production' else 0,
                    scrap_qty=(r['rejected_qty'] if owner=='qc' else r['scrap_qty']) if channel!='production' else 0)
                if any(type(v) is not int or v<0 for v in values.values()): raise ValueError('报工数量无效')
                if owner=='report' and channel=='direct' and r['quantity']!=(values['qualified_qty'] if unit=='CG' else values['qualified_qty']+values['scrap_qty']):
                    raise ValueError('直接登记合格/报废关系错误')
                if not r['voided']:
                    summed=per_op.setdefault((m['id'],channel),0)
                    total=values['production_qty'] if channel=='production' else values['qualified_qty']+values['scrap_qty']
                    per_op[(m['id'],channel)]=summed+total
                    if m['qty'] is None or summed+total>m['qty']: raise ValueError('有效数量超过卡数量')
                    accumulated=effective.setdefault(unit,{}).setdefault(channel,dict(production_qty=0,qualified_qty=0,scrap_qty=0))
                    for k,v in values.items(): accumulated[k]+=v
            receipts={r['request_id']:dict(r) for r in conn.execute('SELECT * FROM request_receipts')}
            receipt_count[owner]=len(receipts)
            for request,r in receipts.items():
                UUID(request); payload=json.loads(r['payload_json']); result=json.loads(r['result_json'])
                if payload.get('action') in ('first_article', 'first_article_void'):
                    _validate_first_article_receipt(owner, payload, result, first_articles, accounts)
                    continue
                prefix,uid=result.get('record_id','').split(':') if ':' in result.get('record_id','') else ('','')
                if (prefix!=owner or uid not in records or not result.get('ok') or not result.get('saved')
                    or payload.get('account_id') not in accounts
                    or type(result.get('revision')) is not int or result['revision']>records[uid]['revision']):
                    raise ValueError('幂等回执与记录/身份不一致')
            audits=[dict(r) for r in conn.execute('SELECT * FROM correction_audit ORDER BY id')]
            audit_count[owner]=len(audits);latest={}
            for a in audits:
                uid=a['record_uid'];before=json.loads(a['before_json']);after=json.loads(a['after_json'])
                if (uid not in records or a['request_id'] not in receipts or a['account_id'] not in accounts
                    or not a['reason'].strip() or after['record_uid']!=uid or before['record_uid']!=uid
                    or after['revision']!=before['revision']+1 or after['revision']>records[uid]['revision']):
                    raise ValueError('更正审计关联或版本不一致')
                if uid in latest and latest[uid]!=before: raise ValueError('更正历史不连续')
                latest[uid]=after
            for uid,after in latest.items():
                if public_record(records[uid])!=after: raise ValueError('最新更正与有效记录不一致')
        return dict(tables=summaries,record_count=record_count,audit_count=audit_count,receipt_count=receipt_count,
                    card_count=len({m['production_order_code'] for m in mappings.values() if m['source_kind']=='card'}),
                    card_operation_count=sum(m['source_kind']=='card' for m in mappings.values()),effective=effective)


def create_recovery_package(target, _allow_invalid=False):
    target=require_isolated_path(str(target),get_config())
    if os.path.exists(target): raise ValueError('备份目标必须是新文件')
    os.makedirs(os.path.dirname(target),exist_ok=True)
    temp=target+'.tmp-'+uuid4().hex
    try:
        with database.SNAPSHOT_LOCK, tempfile.TemporaryDirectory(dir=os.path.dirname(database.DATA_DIR),prefix='recovery-build-') as folder:
            paths,times=publication.snapshot_sources(folder)
            validation_error=None
            try: validation=validate_databases(paths['report'],paths['qc'])
            except (ValueError,sqlite3.Error) as exc:
                if not _allow_invalid: raise
                validation=validate_databases(paths['report'],paths['qc'],check_relations=False)
                validation_error=str(exc)
            cfg=get_config();config=os.path.join(folder,'config.json')
            Path(config).write_text(_json(dict(runtime=cfg,module_version=MODULE_VERSION,data_schema_version=DATA_SCHEMA_VERSION)),encoding='utf-8')
            files={'report.db':paths['report'],'qc.db':paths['qc'],'config.json':config}
            if os.path.isfile(database.SCHEDULER_SNAPSHOT_PATH):
                snap=os.path.join(folder,'scheduler_snapshot.db')
                with closing(publication.readonly(database.SCHEDULER_SNAPSHOT_PATH)) as src,closing(sqlite3.connect(snap)) as dst: src.backup(dst)
                database.verify_sqlite_file(snap);files['scheduler_snapshot.db']=snap
            manifest=dict(package_version=1,module='ReportPanel',module_version=MODULE_VERSION,
                data_schema_version=DATA_SCHEMA_VERSION,publisher_instance_id=cfg['publisher_instance_id'],
                created_at=publication.timestamp(),source_times=times,validation=validation,validation_error=validation_error,
                files=[dict(path=n,size=os.path.getsize(p),sha256=hashlib.sha256(Path(p).read_bytes()).hexdigest()) for n,p in files.items()])
            with zipfile.ZipFile(temp,'x',compression=zipfile.ZIP_DEFLATED) as pack:
                for name,path in files.items(): pack.write(path,name)
                pack.writestr('manifest.json',_json(manifest))
            _read_package(temp,folder+'-verify',check_relations=not _allow_invalid)
            os.replace(temp,target)
        return dict(ok=True,path=target,manifest=manifest,validation=validation)
    finally:
        if os.path.exists(temp): os.remove(temp)


def _read_package(path,folder,check_relations=True):
    """Never extract arbitrary archive paths. Strict allowlist, hashes and full business fingerprints."""
    try:
        with zipfile.ZipFile(path) as pack:
            names=pack.namelist()
            allowed={'manifest.json','config.json','report.db','qc.db','scheduler_snapshot.db'}
            if len(set(names))!=len(names) or not set(names)<=allowed or not {'manifest.json','config.json','report.db','qc.db'}<=set(names):
                raise ValueError('恢复包文件缺失/重复/越界')
            manifest=json.loads(pack.read('manifest.json'))
            if (type(manifest.get('package_version')) is not int or manifest['package_version']!=1
                or manifest.get('module')!='ReportPanel' or type(manifest.get('data_schema_version')) is not int
                    or manifest['data_schema_version'] not in (3,4,5,6,7,8,9) or not manifest.get('module_version')):
                raise ValueError('恢复包模块或结构版本不支持')
            entries={e['path']:e for e in manifest['files']}
            if len(entries)!=len(manifest['files']) or set(entries)!=set(names)-{'manifest.json'}: raise ValueError('清单与包内容不一致')
            os.makedirs(folder,exist_ok=False)
            for name,e in entries.items():
                raw=pack.read(name)
                if type(e['size']) is not int or len(raw)!=e['size'] or hashlib.sha256(raw).hexdigest()!=e['sha256']: raise ValueError('恢复包校验值不一致')
                Path(folder,name).write_bytes(raw)
        report=os.path.join(folder,'report.db');qc=os.path.join(folder,'qc.db')
        for source in (report,qc):
            with closing(publication.readonly(source)) as conn:
                version = manifest['data_schema_version']
                expected = (9 if version >= 9 else min(version, 7)) if source == qc else min(version, 8)
                if conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0]!=expected:
                    raise ValueError('恢复包声明版本与实际数据库结构版本不一致')
        validation=validate_databases(report,qc,check_relations=check_relations)
        if validation['tables']!=manifest['validation']['tables']: raise ValueError('恢复包业务表与备份指纹不一致')
        config=json.loads(Path(folder,'config.json').read_text(encoding='utf-8'))
        if config['data_schema_version']!=manifest['data_schema_version']: raise ValueError('备份配置结构版本不一致')
        if os.path.isfile(os.path.join(folder,'scheduler_snapshot.db')): database.verify_sqlite_file(os.path.join(folder,'scheduler_snapshot.db'))
        return manifest,validation
    except (zipfile.BadZipFile,KeyError,TypeError,UnicodeError) as exc:
        raise ValueError('恢复包损坏或结构不完整: '+str(exc)) from exc
    finally:
        if folder.endswith('-verify') and os.path.isdir(folder): shutil.rmtree(folder)


def _migrate_copy(folder):
    old=(database.DATA_DIR,database.REPORT_DB_PATH,database.QC_DB_PATH,database.SCHEDULER_SNAPSHOT_PATH)
    try:
        database.DATA_DIR=folder;database.REPORT_DB_PATH=os.path.join(folder,'report.db')
        database.QC_DB_PATH=os.path.join(folder,'qc.db');database.SCHEDULER_SNAPSHOT_PATH=os.path.join(folder,'scheduler_snapshot.db')
        database.init_db()
        return validate_databases(database.REPORT_DB_PATH,database.QC_DB_PATH)
    finally:
        database.DATA_DIR,database.REPORT_DB_PATH,database.QC_DB_PATH,database.SCHEDULER_SNAPSHOT_PATH=old


def _activate_directory(stage,current,retained,journal):
    os.replace(current,retained)
    try:
        os.replace(stage,current)
        _set_wal(current)
        validate_databases(os.path.join(current,'report.db'),os.path.join(current,'report_quality.db'))
    except BaseException:
        if os.path.isdir(current): os.replace(current,stage)
        os.replace(retained,current)
        _set_wal(current)
        raise
    os.remove(journal)


def _set_wal(directory):
    if not os.path.isdir(directory): return
    for name in ('report.db','report_quality.db'):
        path=os.path.join(directory,name)
        if not os.path.isfile(path): raise ValueError('完整两库缺失')
        with closing(sqlite3.connect(path)) as conn:
            if conn.execute('PRAGMA journal_mode').fetchone()[0]!='wal':
                if conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]!='wal': raise ValueError('无法恢复WAL模式')


def recover_pending_switch():
    """On startup recover a crash between the two directory renames, before opening SQLite."""
    journal=database.DATA_DIR+'.restore-journal.json'
    if not os.path.isfile(journal): return
    cfg=get_config();body=json.loads(Path(journal).read_text(encoding='utf-8'))
    current=database.DATA_DIR;retained=body['retained'];stage=body['stage']
    parent=os.path.realpath(os.path.dirname(current))
    for path,prefix in ((retained,os.path.basename(current)+'.before-restore-'),(stage,'restore-stage-')):
        require_isolated_path(path,cfg)
        if os.path.realpath(os.path.dirname(path))!=parent or not os.path.basename(path).startswith(prefix): raise ValueError('恢复日志路径不合法')
    if not os.path.isdir(current):
        if not os.path.isdir(retained): raise ValueError('恢复中断，原库目录不可用')
        os.replace(retained,current)
    else:
        try: validate_databases(os.path.join(current,'report.db'),os.path.join(current,'report_quality.db'))
        except (ValueError,sqlite3.Error):
            if not os.path.isdir(retained): raise
            os.replace(current,current+'.failed-restore-'+uuid4().hex);os.replace(retained,current)
    os.remove(journal)


def reconciliation_status():
    value=json.loads(database.get_setting('recovery_reconciliation','{}'))
    value['token']=hashlib.sha256(_json(value).encode('utf8')).hexdigest()
    return value


def reconciliation_guard(request_id=None):
    state=reconciliation_status()
    if state.get('pending') or request_id in state.get('missing_request_ids',[]):
        return dict(ok=False,code='RECOVERY_RECONCILIATION_REQUIRED',
                    message='恢复存在回执或修订缺口，须管理员对照安全备份人工核对；请保留原UUID，禁止直接重试')


@database.business_serialized
def close_recovery_request(request_id,actor,reason):
    from backend.services.reporting import valid_request_id
    if not valid_request_id(request_id) or not isinstance(actor,str) or not actor.strip() or not isinstance(reason,str) or not reason.strip():
        raise ValueError('须填写有效UUID、核对人和逐笔处置结果')
    state=reconciliation_status();state.pop('token')
    if not state.get('restored_at'):raise ValueError('当前没有灾备对账记录')
    for key in ('report','qc'):
        with database.get_db(key) as conn:
            if conn.execute('SELECT 1 FROM request_receipts WHERE request_id=?',(request_id,)).fetchone():
                raise ValueError('原回执存在，请按原回执核查，无需人工结案')
    resolutions=state.setdefault('resolved_requests',{})
    if request_id in resolutions:return dict(ok=True,already_closed=True)
    resolutions[request_id]=dict(actor=actor.strip(),reason=reason.strip(),at=publication.timestamp(),disposition='manual_closed_without_replay')
    state['missing_request_ids']=sorted(set(state.get('missing_request_ids',[]))|{request_id})
    database.set_setting('recovery_reconciliation',_json(state))
    return dict(ok=True,message='已记录人工处置；只结束终端待核查，不证明已保存或未保存，不重放原UUID')


@database.business_serialized
def confirm_reconciliation(token,actor,reason):
    if not isinstance(actor,str) or not actor.strip() or not isinstance(reason,str) or not reason.strip():
        raise ValueError('须填写核对人和核对结果')
    state=reconciliation_status()
    if state.pop('token')!=token or not state.get('pending'):raise ValueError('核对状态已变化，请重新预览')
    state['pending']=False
    state.setdefault('confirmations',[]).append(dict(actor=actor.strip(),reason=reason.strip(),at=publication.timestamp()))
    database.set_setting('recovery_reconciliation',_json(state))
    return dict(ok=True,reconciliation=state)


def _reconciliation_for_restore(folder,package):
    previous=reconciliation_status();previous.pop('token',None)
    missing=set(previous.get('missing_request_ids',[]));gaps=[]
    with closing(sqlite3.connect(os.path.join(folder,'report.db'))) as conn:
        row=conn.execute("SELECT value FROM app_settings WHERE key='recovery_reconciliation'").fetchone()
        backed=json.loads(row[0]) if row else {}
    missing.update(backed.get('missing_request_ids',[]))
    for key,name,table in [('report','report.db','operation_reports'),('qc','qc.db','qc_reports')]:
        with database.get_db(key) as live,closing(sqlite3.connect(os.path.join(folder,name))) as incoming:
            missing.update({r[0] for r in live.execute('SELECT request_id FROM request_receipts')}-
                           {r[0] for r in incoming.execute('SELECT request_id FROM request_receipts')})
            restored={r[0]:r[1] for r in incoming.execute('SELECT record_uid,revision FROM '+table+' WHERE record_uid IS NOT NULL')}
            gaps.extend(dict(channel=key,record_uid=r[0],live_revision=r[1],restored_revision=restored.get(r[0]))
                        for r in live.execute('SELECT record_uid,revision FROM '+table+' WHERE record_uid IS NOT NULL')
                        if restored.get(r[0])!=r[1])
            if key == 'qc':
                restored_first = dict(incoming.execute('SELECT record_uid,revision FROM first_article_checks'))
                gaps.extend(dict(channel='qc', record_kind='first_article', record_uid=r[0],
                                 live_revision=r[1], restored_revision=restored_first.get(r[0]))
                            for r in live.execute('SELECT record_uid,revision FROM first_article_checks')
                            if restored_first.get(r[0]) != r[1])
    return dict(pending=True,restored_at=publication.timestamp(),package=package,
                missing_request_ids=sorted(missing),revision_gaps=gaps,previous=previous,backup_reconciliation=backed,
                resolved_requests=dict(backed.get('resolved_requests',{}),**previous.get('resolved_requests',{})),
                warning='备份之后的历史UUID可能不全；无回执不能证明从未记账。先对照组合备份、原记录和安全包，核对后才能开始新登记。')


def restore_recovery_package(path):
    safety=None;stage=None;owns_journal=False;journal=database.DATA_DIR+'.restore-journal.json'
    try:
        path=require_isolated_path(str(path),get_config())
        from backend.services import backup
        if not backup.wait_idle(): raise ValueError('历史备份仍在运行，请稍后重试')
        with ExitStack() as stack:
            from backend.services.task_catalog import COLLECTION_LOCK
            stack.enter_context(COLLECTION_LOCK)
            for unit in publication.UNITS: stack.enter_context(publication._LOCKS[unit])
            stack.enter_context(database.SNAPSHOT_LOCK)
            stack.enter_context(database.BUSINESS_LOCK)
            stack.enter_context(database.IDENTITY_LOCK)
            if os.path.exists(journal): raise ValueError('先处理前次恢复日志')
            cfg=get_config();stage=tempfile.mkdtemp(dir=os.path.dirname(database.DATA_DIR),prefix='restore-stage-')
            os.rmdir(stage)  # only the newly allocated empty temporary directory
            folder=stage;manifest,validation=_read_package(path,folder)
            if manifest['publisher_instance_id']!=cfg['publisher_instance_id']: raise ValueError('恢复包发布实例不一致，须显式配置原实例')
            high={u:publication._state(u) for u in publication.UNITS}
            live_paths={k:database.get_setting(k,'') for k in database._PATH_SETTINGS}
            _migrate_copy(folder)
            reconciliation=_reconciliation_for_restore(folder,path)
            with closing(sqlite3.connect(os.path.join(folder,'report.db'))) as conn:
                defaults={'task_publication_root':cfg['share_root'],'actual_publication_root':cfg['share_root'],
                          'path_report_output':os.path.join(cfg['backup_dir'],'production'),
                          'path_qc_output':os.path.join(cfg['backup_dir'],'quality'),
                          'path_scheduler_backup':os.path.join(cfg['share_root'],'计划','JJ','versions'),
                          'path_mapping_file':os.path.join(cfg['share_root'],'生产任务','JJ','versions')}
                for key,default in defaults.items():
                    # Restore destination controls paths. A backup cannot redirect writes to its old machine.
                    value=live_paths.get(key) or default
                    require_isolated_path(value,cfg)
                    conn.execute('INSERT OR REPLACE INTO app_settings VALUES (?,?)',(key,value))
                for unit in publication.UNITS:
                    row=conn.execute('SELECT body_json FROM publication_state WHERE unit_code=?',(unit,)).fetchone()
                    state=json.loads(row[0]) if row else dict(high[unit])
                    state['generation']=max(state['generation'],high[unit]['generation'])
                    state['inflight']=False
                    state.pop('reserved_publication_id',None);state.pop('reserved_watermarks',None)
                    conn.execute('INSERT OR REPLACE INTO publication_state VALUES (?,?)',(unit,_json(state)))
                    database.mark_publication(conn,unit)
                conn.commit()
            validation=validate_databases(os.path.join(folder,'report.db'),os.path.join(folder,'qc.db'))
            safety=os.path.join(cfg['backup_dir'],'before-restore-'+uuid4().hex+'.zip')
            saved=create_recovery_package(safety,_allow_invalid=True)
            if not saved.get('ok'):raise ValueError('安全备份失败，禁止激活恢复包')
            reconciliation['safety_backup']=safety
            with closing(sqlite3.connect(os.path.join(folder,'report.db'))) as conn:
                conn.execute('INSERT OR REPLACE INTO app_settings VALUES (?,?)',('recovery_reconciliation',_json(reconciliation)))
                conn.commit()
            # Preserve upgrade checkpoints and auxiliary local artifacts in the retained directory;
            # copy upgrade backups into the active candidate, never rotate them as daily backups.
            upgrades=os.path.join(database.DATA_DIR,'upgrade-backups')
            if os.path.isdir(upgrades): shutil.copytree(upgrades,os.path.join(folder,'upgrade-backups'),dirs_exist_ok=True)
            os.rename(os.path.join(folder,'qc.db'),os.path.join(folder,'report_quality.db'))
            for name in ('report.db','report_quality.db'):
                with closing(sqlite3.connect(os.path.join(folder,name))) as conn:
                    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)');conn.execute('PRAGMA journal_mode=DELETE')
            try:
                for key in ('report','qc'):
                    with database.get_conn(key) as conn:
                        if conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]!=0: raise ValueError('有外部连接，恢复停写失败')
                        conn.execute('PRAGMA journal_mode=DELETE')
                retained=database.DATA_DIR+'.before-restore-'+uuid4().hex
                with open(journal,'x',encoding='utf-8') as stream:
                    owns_journal=True
                    stream.write(_json(dict(stage=folder,retained=retained,safety_backup=safety)))
                    stream.flush();os.fsync(stream.fileno())
                from backend.access_boundary import suspend_access_log
                with suspend_access_log(database.DATA_DIR):
                    _activate_directory(folder,database.DATA_DIR,retained,journal)
                database.DATA_EPOCH=uuid4().hex
            finally:
                _set_wal(database.DATA_DIR)
            auth.SESSIONS.clear()
        for unit in publication.UNITS: publication.request_publication(unit)
        return dict(ok=True,safety_backup=safety,retained_directory=retained,validation=validation,
                    data_schema_version=DATA_SCHEMA_VERSION,publish_state='pending',relogin_required=True,reconciliation=reconciliation)
    except (ValueError,OSError,sqlite3.Error,KeyError,TypeError) as exc:
        if owns_journal and os.path.isfile(journal) and os.path.isdir(database.DATA_DIR): os.remove(journal)
        return dict(ok=False,error='恢复失败，当前数据保留: '+str(exc),safety_backup=safety)
    finally:
        if stage and os.path.isdir(stage): shutil.rmtree(stage)
