"""One-time, local, explicitly confirmed adoption of a legacy six-pack baseline.

This module is never called from login or ordinary collection. The authority and
its receipt travel together in backups; source packets never reconstruct rows.
"""
import hashlib
import json
import os
import socket
import sqlite3
import tempfile
from contextlib import contextmanager, ExitStack
from pathlib import Path
from uuid import uuid4

from backend import database
from backend.runtime_config import get_config, require_isolated_path
from backend.exchange_v1 import _safe_file, immutable_card_projection, card_assignment_evidence
from backend.exchange_v2 import read_publication, card_projection, lifecycle, INITIAL, compare_lifecycle
from backend.services import card_import as collector

PLANNING = True
UNITS = ('JJ',) if PLANNING else ('JJ','HGX','PQ','CG','ZL')


def dumps(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def _unit(unit):
    if unit not in UNITS: raise ValueError('本模块不支持该迁移单位')


def _path():
    return database.get_db_path() if PLANNING else database.REPORT_DB_PATH


@contextmanager
def connection(write=False):
    if write:
        with (database.get_db() if PLANNING else database.get_db('report')) as con:
            yield con
    else:
        con=sqlite3.connect(Path(_path()).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
        con.row_factory=sqlite3.Row
        try: yield con
        finally: con.close()


def _setting(con,key):
    row=con.execute('SELECT value FROM '+('config' if PLANNING else 'app_settings')+' WHERE key=?',(key,)).fetchone()
    return json.loads(row[0]) if row else None


def _insert(con,key,value):
    con.execute('INSERT INTO '+('config' if PLANNING else 'app_settings')+'(key,value) VALUES (?,?)',(key,dumps(value)))


def _source(con,unit):
    if PLANNING: return collector._source(con)
    row=con.execute('SELECT status_json FROM task_sources WHERE unit_code=?',(unit,)).fetchone()
    return json.loads(row[0]) if row else dict(unit_code=unit,version=None)


def _identity():
    return dict(database=str(Path(_path()).resolve()),instance=get_config()['publisher_instance_id'])


def proven_restore_controls(controls,receipts):
    """Restore-only comparison adapter for pre-upgrade control snapshots.

    A persisted controlled-migration proof can establish the missing hashes of
    the exact legacy version. This never changes the restored source/receipt,
    nor permits ordinary collection without its own baseline.
    """
    proofs=[r for r in receipts if r]
    proofs.extend(c['legacy_baseline_proof'] for c in controls if c.get('legacy_baseline_proof'))
    result=[]
    for control in controls:
        adapted=dict(control)
        if control.get('checksums') is None and control.get('catalog_baseline') is None:
            for proof in proofs:
                if (proof.get('identity')==_identity() and proof.get('unit')=='JJ' and proof.get('format_version')==1
                        and proof.get('version')==control.get('version')):
                    candidate=dict(control,checksums=proof['checksums'],catalog_baseline=proof['baseline'])
                    _validate_baseline(candidate)
                    adapted=candidate
                    adapted['legacy_baseline_proof']=proof
                    break
        result.append(adapted)
    return result


def _local_cards(con,unit):
    if PLANNING:
        return [json.loads(r[0]) for r in con.execute('SELECT card_json FROM card_import_cards ORDER BY sfc')]
    rows=con.execute("SELECT m.card_op_id,m.source_card_id,c.body_json FROM op_mapping m LEFT JOIN source_cards c ON c.card_id=m.source_card_id WHERE m.unit_code=? AND m.source_kind='card' ORDER BY m.card_op_id",(unit,)).fetchall()
    cards={}
    for row in rows:
        if row['body_json'] is None: raise ValueError('本地卡归档缺失，停止该单位升级')
        card=json.loads(row['body_json'])
        if not any(o['card_op_id']==row['card_op_id'] and o['unit_code']==unit for o in card['operations']):
            raise ValueError('本地映射与卡部门证据冲突')
        cards[row['source_card_id']]=card
    return list(cards.values())


def _fingerprint(card):
    return dict(projection=digest(dumps(immutable_card_projection(card)).encode('utf8')),
                assignment=digest(dumps(card_assignment_evidence(card)).encode('utf8')),
                lifecycle=lifecycle(card.get('lifecycle',INITIAL)))


def _validate_baseline(source):
    base=source.get('catalog_baseline'); sums=source.get('checksums')
    if (not isinstance(base,dict) or base.get('format')!=1 or base.get('version')!=source.get('version')
            or not isinstance(sums,dict) or len(sums)!=6 or base.get('checksums')!=sums or not isinstance(base.get('cards'),dict)):
        raise ValueError('本地全目录基线损坏或半缺失，请核查权威备份')
    for value in base['cards'].values():
        if not isinstance(value,dict) or set(value)!= {'projection','assignment','lifecycle'}:
            raise ValueError('本地逐卡基线损坏')
        for k in ('projection','assignment'):
            if not isinstance(value[k],str) or len(value[k])!=64 or any(c not in '0123456789abcdef' for c in value[k]):
                raise ValueError('本地逐卡基线摘要损坏')
        lifecycle(value['lifecycle'])
    return base


def _status(con,unit):
    source=_source(con,unit); saved=_setting(con,'catalog_baseline_migration:'+unit)
    base=source.get('catalog_baseline'); sums=source.get('checksums')
    if saved is not None:
        identity=saved.get('identity') if isinstance(saved,dict) else None
        database_id=_setting(con,'catalog_baseline_database_id')
        # Completed proof follows the authority in backups. The historical path
        # stays in the receipt; _identity() still binds unconfirmed previews.
        if (not isinstance(identity,dict) or set(identity)!={'database','instance'}
                or not isinstance(identity.get('database'),str) or not Path(identity['database']).is_absolute()
                or identity.get('instance')!=_identity()['instance']
                or not isinstance(database_id,str) or not database_id or saved.get('database_id')!=database_id
                or saved.get('unit')!=unit or saved.get('format_version')!=1):
            raise ValueError('迁移回执与当前权威库身份不一致')
        base=_validate_baseline(source)
        previous=saved['version']; current=source['version']
        if current['publisher_instance_id']!=previous['publisher_instance_id'] or current['generation']<previous['generation']:
            raise ValueError('当前任务来源与迁移回执冲突')
        if current['generation']==previous['generation'] and current!=previous:
            raise ValueError('当前任务版本与迁移回执冲突')
        if current==previous and (source['checksums']!=saved['checksums'] or base!=saved['baseline']):
            raise ValueError('同版基线摘要与迁移回执不一致')
        audit=_setting(con,'catalog_baseline_migration_audit:'+unit)
        if audit!=dict(actor=saved['actor'],reason=saved['reason'],at=saved['migrated_at'],manifest_sha256=saved['manifest_sha256']):
            raise ValueError('迁移审计缺失或与回执不一致')
        for sfc,old in saved['baseline']['cards'].items():
            new=base['cards'].get(sfc)
            if not new or any(new[k]!=old[k] for k in ('projection','assignment')):
                raise ValueError('当前基线与原迁移回执冲突')
            compare_lifecycle(old['lifecycle'],new['lifecycle'])
        for card in _local_cards(con,unit):
            known=base['cards'].get(card['sfc']); local=_fingerprint(card)
            if not known or any(known[k]!=local[k] for k in ('projection','assignment')):
                raise ValueError('本地卡与当前基线冲突')
            compare_lifecycle(local['lifecycle'],known['lifecycle'])
        message='已完成，存放路径已变更，无需重复升级' if identity['database']!=_identity()['database'] else '已完成，无需重复升级'
        return dict(state='completed',message=message,receipt=saved)
    if not source.get('version'):
        if base is not None or sums is not None or _local_cards(con,unit):
            raise ValueError('本地采集状态半缺失，不能冒充新库')
        return dict(state='not_needed',message='尚未采集，按正常首次采集操作')
    if base is not None:
        _validate_baseline(source)
        return dict(state='not_needed',message='已有完整基线，按正常采集操作')
    if sums is not None:
        if not isinstance(sums,dict) or len(sums)!=6: raise ValueError('本地摘要半缺失，停止升级')
        return dict(state='not_needed',message='已有旧摘要，请按原安全兼容路径核对同版六包')
    if source.get('schema_version',1)!=1: raise ValueError('非V1旧状态缺失基线，停止升级')
    return dict(state='needed',message='需一次性核对本单位已采纳版本完整六包',version=source['version'])


def status(unit):
    _unit(unit)
    if not Path(_path()).is_file(): return dict(state='not_needed',message='新库按正常首次采集操作')
    try:
        with connection() as con:
            con.execute('BEGIN'); return _status(con,unit)
    except (ValueError,KeyError,TypeError,sqlite3.Error) as exc:
        return dict(state='invalid',message='旧状态无法安全升级：'+str(exc))


def _pack(root,name,sha256):
    root=require_isolated_path(str(root),get_config())
    raw=Path(_safe_file(root,name)).read_bytes()
    if digest(raw)!=sha256: raise ValueError('目录manifest与人工核对SHA256不符')
    if not name.startswith('流程卡目录/versions/') or not name.endswith('.manifest.json'):
        raise ValueError('须核对目录manifest的SHA256，不能以总指针hash替代内容证据')
    pointer_raw=Path(_safe_file(root,'current.json')).read_bytes()
    package=read_publication(root,'current.json')
    if 'packages' not in package or len(package['packages'])!=6: raise ValueError('须提供旧成功版本完整六包总指针')
    if name not in package['pointer']['packages']: raise ValueError('目录manifest不属于本次六包')
    bodies={'current.json':pointer_raw}; original={'current.json':pointer_raw,name:raw}
    for rel,part in zip(package['pointer']['packages'],package['packages']):
        body=Path(_safe_file(root,rel)).read_bytes()
        if rel==name and body!=raw: raise ValueError('可信目录manifest在核对期间变化')
        if json.loads(body)!=part['manifest']: raise ValueError('六包核对期间变化')
        bodies[rel]=body; original[rel]=body
        bodies.update(part['files']); original.update(part['files'])
    if any(Path(_safe_file(root,n)).read_bytes()!=v for n,v in original.items()): raise ValueError('六包核对期间变化')
    # Existing complete six-pack reader validates a private immutable byte image.
    with tempfile.TemporaryDirectory(dir=get_config()['temp_dir'],prefix='catalog-preview-') as folder:
        for rel,body in bodies.items():
            dest=Path(folder)/rel;dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(body)
        data=collector._read_cards(folder)
    cards,version=data[:2]
    checksums,schema=(data[2],data[3]) if PLANNING else (data[3],data[2]['schema_version'])
    return cards,version,checksums,schema,original


def _snapshot(con):
    # Includes schema/trigger changes and all local values. It is only a preview
    # binding, never written back or used to reconstruct production records.
    return digest('\n'.join(con.iterdump()).encode('utf8'))


def _observe(con,root,name,sha256,unit):
    state=_status(con,unit)
    if state['state']!='needed': raise ValueError(state['message'])
    cards,version,checksums,schema,bodies=_pack(root,name,sha256)
    source=_source(con,unit)
    if version!=source['version'] or schema!=source.get('schema_version',1):
        raise ValueError('旧六包来源、版本或schema与本单位已采纳版本不符')
    incoming={c['sfc']:c for c in cards}
    local=_local_cards(con,unit)
    expected={o['card_op_id']:(c['sfc'],o) for c in cards for o in c['operations'] if o['unit_code']==unit}
    if PLANNING:
        rows=con.execute('SELECT card_op_id,sfc,operation_json FROM card_import_operations').fetchall()
        actual={r['card_op_id'] for r in rows}
        for row in rows:
            item=expected.get(row['card_op_id'])
            if item is None or row['sfc']!=item[0] or json.loads(row['operation_json'])!=item[1]:
                raise ValueError('本地工序与旧目录不一致，须核查权威备份')
    else:
        actual={r[0] for r in con.execute("SELECT card_op_id FROM op_mapping WHERE unit_code=? AND source_kind='card'",(unit,))}
    if actual!=set(expected):
        raise ValueError('本地卡工序缺失或多余，不能从共享包重建业务')
    for card in local:
        candidate=incoming.get(card['sfc'])
        card_projection(card,2 if 'lifecycle' in card else 1)
        if candidate is None or _fingerprint(candidate)!=_fingerprint(card):
            raise ValueError('旧包缺卡或与本地不可变内容、分配、生命周期冲突')
    # Reuse the unchanged normal builder after explicitly proving the legacy
    # version and all locally held cards; no weakened ordinary-import branch.
    baseline=collector._catalog_baseline(dict(source,checksums=checksums),cards,version,checksums)
    control_update=None
    if PLANNING:
        control=_setting(con,'card_recovery_control')
        if control and control.get('version'):
            if control['version']['publisher_instance_id']!=version['publisher_instance_id']:
                raise ValueError('恢复控制来源与旧六包不一致')
            if control['version']==version and control.get('checksums') is None and control.get('catalog_baseline') is None:
                control_update=dict(control,checksums=checksums,catalog_baseline=baseline)
            elif control['version']['generation']<=version['generation']:
                collector.check_source_control(dict(source,checksums=checksums,catalog_baseline=baseline),control)
            else:
                # A pre-upgrade restore may retain a newer control watermark.
                # Preserve it; require the old baseline to agree with its cards.
                collector.check_source_control(control,dict(source,checksums=checksums,catalog_baseline=baseline))
    evidence=dict(unit=unit,version=version,checksums=checksums,baseline=baseline,
                  manifest=name,manifest_sha256=sha256,files={n:digest(v) for n,v in bodies.items()},
                  verified_local_cards=len(local),identity=_identity(),control_update=control_update)
    stamp=Path(_path()).stat()
    observed=dict(evidence=evidence,snapshot=_snapshot(con),file_identity=[stamp.st_dev,stamp.st_ino])
    return evidence,digest(dumps(observed).encode('utf8')),bodies


def preview(root,manifest,sha256,unit):
    _unit(unit)
    with connection() as con:
        con.execute('BEGIN'); evidence,token,_=_observe(con,root,manifest,sha256,unit)
    return dict(evidence,token=token)


def _backup():
    folder=Path(require_isolated_path(get_config()['backup_dir'],get_config()))
    target=folder/('before-catalog-baseline-'+uuid4().hex+('.db' if PLANNING else '.zip'))
    if PLANNING:
        from backend.services.migrations import backup_database
        backup_database(_path(),target)
    else:
        from backend.services.restore import create_recovery_package
        create_recovery_package(str(target))
    return dict(path=str(target),sha256=digest(target.read_bytes()))


def confirm(root,manifest,sha256,unit,token,actor,reason,acknowledged):
    _unit(unit)
    if acknowledged is not True or not isinstance(actor,str) or not actor.strip() or not isinstance(reason,str) or not reason.strip():
        raise ValueError('必须填写核查人、原因并明确确认可信旧包来源')
    with ExitStack() as stack:
        from backend.maintenance import authority_lease
        stack.enter_context(authority_lease())
        with socket.socket() as probe:
            probe.settimeout(.3)
            if probe.connect_ex(('127.0.0.1',get_config()['port']))==0:
                raise ValueError('请停止本实例服务及后台发布后再确认升级')
        if PLANNING:
            from backend.services.plan_publication import _publication_lock
            stack.enter_context(collector._IMPORT_LOCK)
            stack.enter_context(_publication_lock()); stack.enter_context(database.activation_lock())
            stack.enter_context(database.DATABASE_LOCK)
        else:
            from backend.services import publication
            stack.enter_context(collector._LOCKS[unit]);stack.enter_context(publication._LOCKS[unit])
            stack.enter_context(database.SNAPSHOT_LOCK);stack.enter_context(database.BUSINESS_LOCK)
        with connection() as con:
            con.execute('BEGIN'); state=_status(con,unit)
            if state['state']=='completed':
                saved=state['receipt']
                if saved['confirmation_token']==token and saved['manifest_sha256']==sha256: return saved
                raise ValueError('已完成，无需重复升级；禁止更换旧包或回退基线')
            evidence,current,bodies=_observe(con,root,manifest,sha256,unit)
            if token!=current: raise ValueError('预览后本地或旧包已变化，请重新核对')
        backup=_backup()
        with connection(write=True) as con:
            con.execute('BEGIN IMMEDIATE')
            evidence,current,bodies=_observe(con,root,manifest,sha256,unit)
            if token!=current: raise ValueError('备份期间本地或旧包变化，请重新核对')
            database_id=_setting(con,'catalog_baseline_database_id')
            if database_id is None:
                database_id=str(uuid4());_insert(con,'catalog_baseline_database_id',database_id)
            from backend.protocol_time import protocol_time
            from datetime import datetime,timezone
            receipt=dict(evidence,format_version=1,database_id=database_id,confirmation_token=token,
                         actor=actor.strip(),reason=reason.strip(),backup=backup,migrated_at=protocol_time(datetime.now(timezone.utc).isoformat()))
            source=_source(con,unit);source.update(checksums=evidence['checksums'],catalog_baseline=evidence['baseline'])
            if PLANNING:
                con.execute("UPDATE config SET value=? WHERE key='card_import_source'",(dumps(source),))
                if evidence['control_update'] is not None:
                    con.execute("UPDATE config SET value=? WHERE key='card_recovery_control'",(dumps(evidence['control_update']),))
            else:
                con.execute('UPDATE task_sources SET status_json=? WHERE unit_code=?',(dumps(source),unit))
            _insert(con,'catalog_baseline_migration:'+unit,receipt)
            _insert(con,'catalog_baseline_migration_audit:'+unit,dict(actor=receipt['actor'],reason=receipt['reason'],at=receipt['migrated_at'],manifest_sha256=sha256))
    return receipt
