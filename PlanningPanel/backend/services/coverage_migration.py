"""Controlled V1 plan Coverage migration, independent of the first V2 publication."""
import hashlib
import json
import os
from pathlib import Path

from backend import database
from backend.exchange_v1 import _manifest, _safe_file
from backend.runtime_config import get_config, require_isolated_path
from backend.services import plan_publication as pp
from backend.services.plan_recovery import read_snapshot, setting
from backend.services.plan_state import now


def _archive(root,package):
    manifest=package['manifest']
    if manifest['schema_version']!=1:return
    if manifest['publisher_instance_id']!=get_config()['publisher_instance_id']:raise ValueError('旧计划包来源不符')
    read_snapshot(package)
    name='计划/JJ/versions/%d-%s.manifest.json'%(manifest['generation'],manifest['publication_id'])
    raw=Path(_safe_file(str(root),name)).read_bytes()
    if json.loads(raw)!=manifest:raise ValueError('旧计划包核对期间变化')
    digest=hashlib.sha256(raw).hexdigest();archive=Path(require_isolated_path(get_config()['backup_dir'],get_config())).resolve()/'coverage-upgrade-evidence'/digest
    data=Path(database.get_db_path()).resolve().parent
    if archive==data or data in archive.parents or archive in data.parents:raise ValueError('旧包保全目录不得与权威数据目录重叠')
    for relative,body in dict(package['files'],**{name:raw}).items():
        target=archive/relative;target.parent.mkdir(parents=True,exist_ok=True)
        if target.exists():
            if target.read_bytes()!=body:raise ValueError('本地旧计划包保全副本冲突')
        else:
            with target.open('xb') as stream:
                stream.write(body);stream.flush();os.fsync(stream.fileno())
    return dict(root=str(archive),manifest_name=name,manifest_sha256=digest,publication_id=manifest['publication_id'])


def preserve_before_v2(root,package):
    saved=_archive(root,package)
    if saved:
        with database.get_db() as con:
            con.execute('INSERT OR REPLACE INTO config VALUES (?,?)',('coverage_legacy_archive:JJ',pp.dumps(saved)))


def _observe(con,root,name,digest,unit):
    if unit!='JJ':raise ValueError('计划迁移只允许JJ')
    root=require_isolated_path(root,get_config());path=Path(_safe_file(root,name));raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('旧包manifest与人工核对hash不符')
    manifest,files=_manifest(root,name,1)
    if json.loads(raw)!=manifest or path.read_bytes()!=raw:raise ValueError('旧包核对期间变化')
    if manifest['publisher_instance_id']!=get_config()['publisher_instance_id']:raise ValueError('旧包不是本机计划发布者')
    snapshot=read_snapshot(dict(manifest=manifest,files=files))
    local=pp._capture(con);version=json.loads(local[2]).get('version') if local[2] else None;old=snapshot['task_version']
    if not old or not version or old['publisher_instance_id']!=version['publisher_instance_id'] or old['generation']>version['generation'] or old['generation']==version['generation'] and old['publication_id']!=version['publication_id']:raise ValueError('旧计划任务来源与本地已验卡证据不符')
    if not set(snapshot['covered'])<=set(local[1]):raise ValueError('旧覆盖缺本地已验工序；禁止从共享重建计划')
    evidence=dict(manifest=manifest,manifest_name=name,manifest_sha256=digest,coverage=dict(plan=dict(covered=sorted(snapshot['covered']),publication_id=manifest['publication_id'],published_at=manifest['published_at'],available=1)))
    observed=dict(evidence=evidence,local=local,instance=get_config()['publisher_instance_id'],database=str(Path(database.get_db_path()).resolve()),migrated=setting(con,'coverage_migration:JJ'))
    return evidence,hashlib.sha256(pp.dumps(observed).encode('utf8')).hexdigest()


def preview(root,name,digest,unit='JJ'):
    with database.read_db() as con:
        con.execute('BEGIN');evidence,token=_observe(con,root,name,digest,unit)
    return dict(evidence,token=token)


def confirm(root,name,digest,unit,token,actor,reason,acknowledged):
    if unit!='JJ':raise ValueError('计划迁移只允许JJ')
    if acknowledged is not True or not isinstance(actor,str) or not actor.strip() or not isinstance(reason,str) or not reason.strip():raise ValueError('必须填写核查人、原因并明确确认可信旧包来源')
    with pp._publication_lock(),database.activation_lock(),database.get_db() as con:
        con.execute('BEGIN IMMEDIATE')
        saved=setting(con,'coverage_migration:JJ')
        if saved:
            if saved['manifest']['publisher_instance_id']!=get_config()['publisher_instance_id']:raise ValueError('迁移记录与当前本机发布实例不符')
            if saved['manifest_sha256']==digest and saved['confirmation_token']==token:return saved
            raise ValueError('已有受控迁移记录，禁止更换旧包')
        evidence,current=_observe(con,root,name,digest,unit)
        if token!=current:raise ValueError('预览后本地或旧包已变化，请重新核对')
        result=dict(evidence,format_version=1,confirmation_token=token,actor=actor.strip(),reason=reason.strip(),migrated_at=now().isoformat())
        manifest,files=_manifest(root,name,1)
        result['archive']=_archive(root,dict(manifest=manifest,files=files))
        if result['archive']['manifest_sha256']!=digest:raise ValueError('保全期间旧包变化')
        con.execute('INSERT INTO config VALUES (?,?)',('coverage_migration:JJ',pp.dumps(result)))
    return result
