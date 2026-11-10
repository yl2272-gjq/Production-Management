"""Explicit local migration of verified V1 Coverage; never reconstruct business rows."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from uuid import UUID

from backend import database
from backend.exchange_v1 import _manifest, _safe_file, validate_card_projection
from backend.protocol_time import parse_time
from backend.runtime_config import get_config, require_isolated_path
from backend.services import publication


def dumps(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def setting(con,key):
    row=con.execute('SELECT value FROM app_settings WHERE key=?',(key,)).fetchone()
    return json.loads(row[0]) if row else None


def save(con,key,value):
    con.execute('INSERT OR REPLACE INTO app_settings VALUES (?,?)',(key,dumps(value)))


def _archive(root,name,digest,unit):
    evidence,files=read_legacy(root,name,digest,unit)
    raw=Path(_safe_file(root,name)).read_bytes()
    if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('旧包保全期间变化')
    archive=Path(require_isolated_path(get_config()['backup_dir'],get_config())).resolve()/'coverage-upgrade-evidence'/digest
    data=Path(database.DATA_DIR).resolve()
    if archive==data or data in archive.parents or archive in data.parents:raise ValueError('旧包保全目录不得与权威数据目录重叠')
    for relative,body in dict(files,**{name:raw}).items():
        target=archive/relative;target.parent.mkdir(parents=True,exist_ok=True)
        if target.exists():
            if target.read_bytes()!=body:raise ValueError('本地旧包保全副本冲突，停止首次V2发布')
        else:
            with target.open('xb') as stream:
                stream.write(body);stream.flush();os.fsync(stream.fileno())
    return dict(root=str(archive),manifest_name=name,manifest_sha256=digest,publication_id=evidence['manifest']['publication_id'])


def preserve_before_v2(root,package,unit):
    """Keep verified immutable V1 bytes locally; this does not adopt any Coverage."""
    m=package['manifest']
    if m['schema_version']!=1 or not m.get('task_publication_id'):return
    with database.get_db('report') as con:
        migrated=setting(con,'coverage_migration:'+unit)
    if migrated:
        saved=migrated['archive']
        verified,_=read_legacy(saved['root'],saved['manifest_name'],saved['manifest_sha256'],unit)
        if any(verified[k]!=migrated[k] for k in verified):raise ValueError('迁移原始保全证据不符')
        return
    name='报工数据/%s/versions/%d-%s.manifest.json'%(unit,m['generation'],m['publication_id'])
    digest=hashlib.sha256(Path(_safe_file(root,name)).read_bytes()).hexdigest()
    saved=_archive(root,name,digest,unit)
    with database.get_db('report') as con:
        save(con,'coverage_legacy_archive:'+unit,saved)


def _id(value):
    if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{64}',value):
        raise ValueError('旧包工序身份无效')


def read_legacy(root,name,digest,unit):
    publication._check_unit(unit)
    root=require_isolated_path(root,get_config())
    raw=Path(_safe_file(root,name)).read_bytes()
    if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('旧包manifest与人工核对hash不符')
    m,files=_manifest(root,name,1)
    if json.loads(raw)!=m or Path(_safe_file(root,name)).read_bytes()!=raw:raise ValueError('旧包核对期间变化')
    if (m['publisher']!='ReportPanel' or m['publisher_instance_id']!=get_config()['publisher_instance_id'] or
        m.get('unit_code')!=unit or len(files)!=1):raise ValueError('旧包发布者/本机实例/单位不符')
    file,body=next(iter(files.items()))
    if not file.startswith('报工数据/'+unit+'/versions/') or not file.endswith('.db'):raise ValueError('旧包文件角色不符')
    channels=('direct',) if unit in ('CG','ZL') else ('production','quality')
    with tempfile.TemporaryDirectory(dir=database.DATA_DIR,prefix='coverage-check-') as folder:
        path=Path(folder)/'old.db';path.write_bytes(body)
        with closing(publication.readonly(str(path))) as con, closing(sqlite3.connect(':memory:')) as shape:
            if con.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('旧包SQLite完整性失败')
            shape.executescript(publication.DDL)
            tables={r[0] for r in shape.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}!=tables:raise ValueError('旧包白名单表不符')
            if con.execute("SELECT 1 FROM sqlite_master WHERE type IN ('view','trigger')").fetchone():raise ValueError('旧包含非交换对象')
            for table in tables:
                if [r[1] for r in con.execute('PRAGMA table_info('+table+')')]!=[r[1] for r in shape.execute('PRAGMA table_info('+table+')')]:raise ValueError('旧包字段不符')
            meta_rows=con.execute('SELECT * FROM PackageMeta').fetchall()
            if len({r[0] for r in meta_rows})!=len(meta_rows):raise ValueError('旧包元数据键重复')
            meta={r[0]:json.loads(r[1]) for r in meta_rows}
            if set(meta)-{'first_article_v1'}!= {'schema_version','unit_code','task_version','source_times'} or meta['schema_version']!=1 or meta['unit_code']!=unit:raise ValueError('旧包元数据不符')
            if 'first_article_v1' in meta:
                from backend.services import first_article_exchange
                if unit!='JJ':raise ValueError('首件扩展无效：只允许机加车间')
                first_article=first_article_exchange.validate_extension(meta['first_article_v1'])
                if first_article['covered'] and meta['task_version'] is None:raise ValueError('首件扩展无效：覆盖工序缺采用任务版本')
            version=meta['task_version']
            if not isinstance(version,dict) or set(version)!= {'publisher_instance_id','publication_id','generation','published_at'}:raise ValueError('旧包任务证据缺失')
            UUID(version['publication_id']);parse_time(version['published_at'])
            if type(version['generation']) is not int or version['generation']<1:raise ValueError('旧包任务代次无效')
            if set(meta['source_times'])!={'report','qc'}:raise ValueError('旧包快照时间缺失')
            for at in meta['source_times'].values():parse_time(at)
            if any(m.get(k)!=v for k,v in dict(task_publication_id=version['publication_id'],task_generation=version['generation'],source_times=meta['source_times']).items()):raise ValueError('旧包任务引用不一致')
            coverage={}
            for row in con.execute('SELECT * FROM Coverage'):
                c=dict(row);channel=c['channel'];ids=json.loads(c['covered_card_op_ids_json'])
                if c['source_kind']!='actual' or c['unit_code']!=unit or channel not in channels or channel in coverage:raise ValueError('旧包覆盖通道无效')
                if not isinstance(ids,list) or len(ids)!=len(set(ids)):raise ValueError('旧包覆盖成员无效')
                for oid in ids:_id(oid)
                if type(c['available']) is not int or c['available'] not in (0,1):raise ValueError('旧包覆盖标志无效')
                if c['available']:
                    if (c['status'],c['last_success_publication_id'],c['last_success_at'])!=('ok',m['publication_id'],m['published_at']):raise ValueError('旧包缺少本发布者成功证据')
                elif ids or c['last_success_publication_id'] is not None or c['last_success_at'] is not None or c['status'] not in ('never_connected','refresh_failed','unsupported'):raise ValueError('旧包不可用覆盖无效')
                coverage[channel]=dict(covered=sorted(ids),publication_id=c['last_success_publication_id'],published_at=c['last_success_at'],available=c['available'])
            if set(coverage)!=set(channels):raise ValueError('旧包通道缺失')
            references=set();record_ids=set()
            for row in con.execute('SELECT * FROM ActualRow'):
                r=dict(row);channel=r['channel'];_id(r['card_op_id'])
                if r['record_id'] in record_ids:raise ValueError('旧包登记身份重复')
                record_ids.add(r['record_id'])
                references.add(r['card_op_id'])
                if channel not in channels or r['unit_code']!=unit or type(r['revision']) is not int or r['revision']<1 or type(r['voided']) is not int or r['voided'] not in (0,1):raise ValueError('旧包登记字段无效')
                prefix='qc:' if channel=='quality' else 'report:'
                if not r['record_id'].startswith(prefix):raise ValueError('旧包登记身份无效')
                UUID(r['record_id'][len(prefix):]);parse_time(r['recorded_at'])
                for k in ('production_qty','qualified_qty','scrap_qty'):
                    if not isinstance(r[k],str) or not re.fullmatch('0|[1-9][0-9]*',r[k]):raise ValueError('旧包数量无效')
                if channel=='production' and (r['qualified_qty']!='0' or r['scrap_qty']!='0') or channel!='production' and r['production_qty']!='0':raise ValueError('旧包生产/质量通道混合')
                if (type(r['task_generation']) is not int or r['task_generation']<1 or r['task_generation']>version['generation'] or
                    r['task_generation']==version['generation'] and r['task_publication_id']!=version['publication_id']):raise ValueError('旧包登记任务引用无效')
                UUID(r['task_publication_id'])
            return dict(manifest=m,manifest_sha256=digest,manifest_name=name,coverage=coverage,task_version=version,record_references=sorted(references)),files


def _observe(con,root,name,digest,unit):
    evidence,_=read_legacy(root,name,digest,unit)
    local=con.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit,)).fetchone()
    source=json.loads(local[0]) if local else {};version=source.get('version')
    old=evidence['task_version']
    if not version or old['publisher_instance_id']!=version['publisher_instance_id'] or old['generation']>version['generation'] or old['generation']==version['generation'] and old['publication_id']!=version['publication_id']:raise ValueError('旧包任务来源与本机已验卡证据不符')
    known=set()
    for row in con.execute("SELECT m.card_op_id,c.body_json FROM op_mapping m JOIN source_cards c ON c.card_id=m.source_card_id WHERE m.unit_code=? AND m.source_kind='card'",(unit,)):
        card=json.loads(row['body_json']);validate_card_projection(card)
        if not any(o['card_op_id']==row['card_op_id'] and o['unit_code']==unit for o in card['operations']):raise ValueError('本地卡工序分配证据不符')
        known.add(row['card_op_id'])
    if not set(evidence['record_references'])<=known:raise ValueError('旧包登记引用没有本机已验卡工序证据')
    for channel,anchor in evidence['coverage'].items():
        ids=set(anchor['covered'])
        if not ids<=known:raise ValueError('旧覆盖成员没有本机已验卡工序证据')
        current={r[0] for r in con.execute('SELECT card_op_id FROM channel_coverage WHERE unit_code=? AND channel=?',(unit,channel))}
        if current-ids:raise ValueError('当前覆盖含旧包未证明成员，不能套用旧成功锚；请核查当前成功包')
    state_row=con.execute('SELECT body_json FROM publication_state WHERE unit_code=?',(unit,)).fetchone()
    publication_state=json.loads(state_row[0]) if state_row else {}
    current_success=None
    if publication_state.get('generation',0)>evidence['manifest']['generation'] and publication_state.get('publication_id'):
        package=publication.read_publication(publication.root_path(),'报工数据/'+unit+'/current.json')
        m=package['manifest']
        if m['publisher_instance_id']!=get_config()['publisher_instance_id'] or m['generation']<publication_state['generation']:raise ValueError('当前成功发布证据冲突，请先核查')
        current_success=m
        with tempfile.TemporaryDirectory(dir=database.DATA_DIR,prefix='coverage-current-') as folder:
            path=Path(folder)/'current.db';path.write_bytes(next(iter(package['files'].values())))
            with closing(publication.readonly(str(path))) as current_db:
                for c in current_db.execute('SELECT * FROM Coverage WHERE available=1'):
                    old_anchor=evidence['coverage'].get(c['channel'])
                    if not old_anchor or (c['last_success_publication_id'],c['last_success_at'])!=(old_anchor['publication_id'],old_anchor['published_at']):raise ValueError('已有较新成功覆盖，拒绝冲突的旧包迁移')
    observed=dict(evidence=evidence,source=source,instance=get_config()['publisher_instance_id'],database=str(Path(database.REPORT_DB_PATH).resolve()),
        states=[list(r) for r in con.execute('SELECT * FROM ChannelState WHERE unit_code=? ORDER BY channel',(unit,))],
        members=[list(r) for r in con.execute('SELECT * FROM channel_coverage WHERE unit_code=? ORDER BY channel,card_op_id',(unit,))],
        migrated=setting(con,'coverage_migration:'+unit),refresh=setting(con,'coverage_migration_refresh:'+unit),publication_state=publication_state,current_success=current_success)
    token=hashlib.sha256(dumps(observed).encode('utf8')).hexdigest()
    return evidence,token


def preview(root,name,digest,unit):
    with database.get_db('report') as con:
        con.execute('BEGIN')
        evidence,token=_observe(con,root,name,digest,unit)
    return dict(evidence,token=token)


def confirm(root,name,digest,unit,token,actor,reason,acknowledged):
    publication._check_unit(unit)
    if acknowledged is not True or not isinstance(actor,str) or not actor.strip() or not isinstance(reason,str) or not reason.strip():raise ValueError('必须填写核查人、原因并明确确认可信旧包来源')
    with publication._LOCKS[unit],database.BUSINESS_LOCK,database.get_db('report') as con:
        con.execute('BEGIN IMMEDIATE')
        saved=setting(con,'coverage_migration:'+unit)
        if saved:
            if saved['manifest']['publisher_instance_id']!=get_config()['publisher_instance_id']:raise ValueError('迁移记录与当前本机发布实例不符')
            if saved['manifest_sha256']==digest and saved['confirmation_token']==token:return saved
            raise ValueError('本单位已有受控迁移记录，禁止更换旧包或覆盖成功证据')
        evidence,current=_observe(con,root,name,digest,unit)
        if token!=current:raise ValueError('预览后本地或旧包已变化，请重新核对')
        result=dict(evidence,format_version=1,confirmation_token=token,actor=actor.strip(),reason=reason.strip(),migrated_at=publication.timestamp())
        result['archive']=_archive(root,name,digest,unit)
        for channel,anchor in result['coverage'].items():
            for oid in anchor['covered']:
                con.execute('INSERT OR IGNORE INTO channel_coverage VALUES (?,?,?,?,?)',(unit,channel,oid,'legacy_publication:'+digest,anchor['published_at']))
        save(con,'coverage_migration:'+unit,result)
        database.mark_publication(con,unit)
    return result
