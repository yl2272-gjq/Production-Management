"""Complete Dashboard authority packages; display caches are explicitly disposable."""
import hashlib,json,os,sqlite3,tempfile,zipfile
from pathlib import Path
from contextlib import closing
from datetime import datetime,timezone
from uuid import uuid4
from backend.runtime_config import get_config,require_isolated_path
from backend.control_store import _LOCK,digest

TABLES={'SourceControl':('source','value'),'ControlVersion':('source','value'),'HiddenGroup':('group_key','sfcs_json')}

def _path(value):return Path(require_isolated_path(str(value),get_config()))

def _inventory(path,resuming=False,allow_empty=False):
    # A verified pending operation may need SQLite hot-journal rollback before
    # its authority is readable again. Ordinary preview stays strictly readonly.
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+('?mode=rw' if resuming else '?mode=ro'),uri=True)) as con:
        if con.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('控制库损坏')
        tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables and allow_empty:return None
        if tables not in (set(TABLES),set(TABLES)|{'RecoveryAudit'}):raise ValueError('控制库结构不支持')
        rows={}
        for table,columns in TABLES.items():
            if tuple(r[1] for r in con.execute('PRAGMA table_info('+table+')'))!=columns:raise ValueError('控制库字段不支持')
            rows[table]=[list(r) for r in con.execute('SELECT * FROM '+table+' ORDER BY 1')]
        controls={k:json.loads(v) for k,v in rows['SourceControl']};versions={k:json.loads(v) for k,v in rows['ControlVersion']}
        if set(controls)!=set(versions):raise ValueError('控制高水位关联不完整')
        for key,c in controls.items():
            v=c['version']
            if key not in ('card','plan','actual:JJ','actual:HGX','actual:PQ','actual:CG','actual:ZL') or v!=versions[key] or type(v['generation']) is not int or v['generation']<1 or c['schema'] not in (1,2):raise ValueError('控制来源或版本无效')
            if not isinstance(c['memory'],dict) or not isinstance(c['checksums'],dict):raise ValueError('控制记忆格式错误')
            if key=='card':
                from backend.exchange_v2 import lifecycle
                for item in c['memory'].values():
                    lifecycle(item['lifecycle'])
                    if any(not isinstance(item[k],str) or len(item[k])!=64 for k in ('projection','assignment')):raise ValueError('逐卡比较指纹缺失')
        for key,value in rows['HiddenGroup']:
            if not isinstance(json.loads(value),list):raise ValueError('隐藏状态格式错误')
        rows['RecoveryAudit']=[list(r) for r in con.execute('SELECT * FROM RecoveryAudit ORDER BY id')] if 'RecoveryAudit' in tables else []
        return rows

def _read(path,folder):
    with zipfile.ZipFile(path) as z:
        if sorted(z.namelist())!=['control_state.db','control_state.db.required','manifest.json']:raise ValueError('控制恢复包集合错误')
        m=json.loads(z.read('manifest.json'));raw=z.read('control_state.db')
        if m.get('module')!='Dashboard' or m.get('package_version')!=1 or m['sha256']!=hashlib.sha256(raw).hexdigest() or z.read('control_state.db.required')!=b'':raise ValueError('控制恢复包清单或hash错误')
    db=Path(folder)/'incoming.db';db.write_bytes(raw)
    rows=_inventory(db)
    if m['inventory_digest']!=digest(rows):raise ValueError('控制恢复包内容与清单不符')
    return m,rows

def backup(cache,target):
    target=_path(target);target.parent.mkdir(parents=True,exist_ok=True)
    if target.exists():raise ValueError('备份须为新文件')
    temp=target.with_name(target.name+'.tmp-'+uuid4().hex)
    with _LOCK,tempfile.TemporaryDirectory(dir=get_config()['temp_dir']) as folder:
        try:
            db=Path(folder)/'control.db';cache.control.backup(str(db));rows=_inventory(db)
            m=dict(module='Dashboard',package_version=1,created_at=datetime.now(timezone.utc).isoformat(),
                sha256=hashlib.sha256(db.read_bytes()).hexdigest(),inventory_digest=digest(rows),
                sources={k:json.loads(v) for k,v in rows['ControlVersion']},hidden_count=len(rows['HiddenGroup']),
                scope='控制来源/实例/schema/代次/逐卡生命周期/比较指纹/隐藏偏好及恢复审计；展示缓存需重新采集')
            with zipfile.ZipFile(temp,'x',compression=zipfile.ZIP_DEFLATED) as z:
                z.write(db,'control_state.db');z.writestr('control_state.db.required',b'');z.writestr('manifest.json',json.dumps(m,ensure_ascii=False))
            _read(temp,folder);os.replace(temp,target)
            return dict(ok=True,path=str(target),manifest=m)
        finally:
            if temp.exists():temp.unlink()

def preview(cache,package):
    package=_path(package)
    with _LOCK,tempfile.TemporaryDirectory(dir=get_config()['temp_dir']) as folder:
        m,rows=_read(package,folder)
        journal=_pending(cache,hashlib.sha256(package.read_bytes()).hexdigest())
        current=_inventory(cache.control.path,resuming=bool(journal),allow_empty=bool(journal and journal.get('authority_missing'))) if Path(cache.control.path).exists() else None
        if current:
            old={k:json.loads(v) for k,v in current['SourceControl']}
            for k,v in rows['SourceControl']:
                incoming=json.loads(v)
                if k in old and any(incoming['version'][f]!=old[k]['version'][f] for f in ('publisher','publisher_instance_id')):raise ValueError('控制备份来源实例不同，禁止普通恢复')
        value=dict(package=str(package),package_hash=hashlib.sha256(package.read_bytes()).hexdigest(),manifest=m,
            current_digest=digest(current),current_sources={} if current is None else {k:json.loads(v) for k,v in current['ControlVersion']},
            warning='旧控制恢复会改变已采纳高水位；须暂停采集，核对三来源组合，保留安全包；不从展示缓存重造权威')
        value['token']=digest(value)
        return value


def _pending(cache,package_hash):
    pending=Path(cache.control.path+'.recovery-pending')
    if not pending.exists():return None
    journal=json.loads(pending.read_text(encoding='utf8'));safety=_path(journal['safety_backup'])
    if journal.get('package_hash')!=package_hash or safety.parent!=_path(get_config()['backup_dir']) or not safety.is_file():
        raise ValueError('中断恢复只能使用同一已校验包及原安全备份继续')
    if hashlib.sha256(safety.read_bytes()).hexdigest()!=journal['safety_hash']:raise ValueError('恢复前安全包变化，禁止继续')
    return journal

def restore(cache,package,token,actor):
    from backend.source_cache import _LOCK as cache_lock,_REFRESH_LOCK
    if not isinstance(actor,str) or not actor.strip():raise ValueError('必须记录恢复操作人')
    with _REFRESH_LOCK,cache_lock,_LOCK:
        value=preview(cache,package)
        if value['token']!=token:raise ValueError('恢复预览后数据变化，请重新核查')
        root=_path(get_config()['backup_dir']);root.mkdir(parents=True,exist_ok=True)
        pending=Path(cache.control.path+'.recovery-pending')
        safety=root/('dashboard-before-restore-'+uuid4().hex+'.zip')
        authority_missing=not Path(cache.control.path).exists()
        if pending.exists():
            journal=_pending(cache,value['package_hash'])
            safety=_path(journal['safety_backup'])
            if journal.get('package_hash')!=value['package_hash'] or safety.parent!=root or not safety.is_file():
                raise ValueError('中断恢复只能使用同一已校验包及原安全备份继续')
            if hashlib.sha256(safety.read_bytes()).hexdigest()!=journal['safety_hash']:raise ValueError('恢复前安全包变化，禁止继续')
        elif Path(cache.control.path).exists():backup(cache,safety)
        else:
            with zipfile.ZipFile(safety,'x') as z:
                z.writestr('missing-control.json',json.dumps(dict(authority_missing=True,cache_path=cache.path)))
                if Path(cache.path).exists():
                    with tempfile.TemporaryDirectory(dir=get_config()['temp_dir']) as d:
                        saved=Path(d)/'cache.db'
                        with closing(sqlite3.connect(cache.path)) as src,closing(sqlite3.connect(str(saved))) as dst:src.backup(dst)
                        z.write(saved,'source_cache.db')
        pending.parent.mkdir(parents=True,exist_ok=True)
        if not pending.exists():
            with pending.open('x',encoding='utf8') as stream:
                json.dump(dict(package=str(package),package_hash=value['package_hash'],safety_backup=str(safety),authority_missing=authority_missing,
                               safety_hash=hashlib.sha256(safety.read_bytes()).hexdigest()),stream)
                stream.flush();os.fsync(stream.fileno())
        with tempfile.TemporaryDirectory(dir=get_config()['temp_dir']) as folder:
            _,rows=_read(_path(package),folder)
            with closing(sqlite3.connect(cache.control.path)) as con:
                try:
                    con.execute('BEGIN IMMEDIATE')
                    for table,columns in TABLES.items():
                        con.execute('CREATE TABLE IF NOT EXISTS '+table+'('+columns[0]+' TEXT PRIMARY KEY,'+columns[1]+' TEXT NOT NULL)')
                        con.execute('DELETE FROM '+table);con.executemany('INSERT INTO '+table+' VALUES (?,?)',rows[table])
                    con.execute('CREATE TABLE IF NOT EXISTS RecoveryAudit(id TEXT PRIMARY KEY,at TEXT,actor TEXT,detail_json TEXT)')
                    con.executemany('INSERT OR IGNORE INTO RecoveryAudit VALUES (?,?,?,?)',rows['RecoveryAudit'])
                    con.execute('INSERT INTO RecoveryAudit VALUES (?,?,?,?)',(uuid4().hex,datetime.now(timezone.utc).isoformat(),actor,json.dumps(value,ensure_ascii=False)))
                    con.commit()
                except BaseException:
                    con.rollback();raise
        Path(cache.control.path+'.required').touch()
        pending.unlink()
        return dict(ok=True,safety_backup=str(safety),message='控制权威已恢复；请按原来源重新采集展示缓存')


def main():
    """Local maintenance command: explicit config and stopped dashboard only."""
    import argparse
    from backend.runtime_config import load_config,check_port
    from backend.source_cache import SourceCache
    parser=argparse.ArgumentParser(description='看板控制权威灾备；先停止本实例看板服务')
    parser.add_argument('--config',required=True)
    parser.add_argument('action',choices=['backup','preview','restore'])
    parser.add_argument('package');parser.add_argument('--token');parser.add_argument('--actor')
    args=parser.parse_args();cfg=load_config(args.config);os.environ['CNC_CONFIG']=str(Path(args.config).resolve())
    check_port(cfg['host'],cfg['port'])
    cache=SourceCache(cfg['data_dir'],{})
    if args.action=='backup':result=backup(cache,args.package)
    elif args.action=='preview':result=preview(cache,args.package)
    else:result=restore(cache,args.package,args.token,args.actor)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
