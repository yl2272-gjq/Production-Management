"""One-time offline authority maintenance; never part of daily startup/login."""
import argparse
import hashlib
import json
import os
import shutil
import socket
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parent))


def prepare_schema():
    """Preserve unopened DB/WAL/SHM bytes before any health/schema operation."""
    from backend import database
    from backend.runtime_config import get_config,require_isolated_path
    from backend.maintenance import authority_lease
    cfg=get_config()
    with authority_lease():
        with socket.socket() as probe:
            probe.settimeout(.3)
            if probe.connect_ex(('127.0.0.1',cfg['port']))==0:
                raise ValueError('请停止本实例服务及后台发布后再预览升级')
        folder=Path(require_isolated_path(cfg['backup_dir'],cfg))/('before-catalog-schema-'+uuid4().hex)
        folder.mkdir(parents=True,exist_ok=False)
        records=[]
        for p in Path(cfg['data_dir']).iterdir():
            if p.is_file() and (p.suffix=='.db' or p.name.endswith(('.db-wal','.db-shm','.db-journal'))):
                dst=folder/p.name;shutil.copy2(p,dst)
                sha=hashlib.sha256(p.read_bytes()).hexdigest()
                if hashlib.sha256(dst.read_bytes()).hexdigest()!=sha: raise ValueError('权威库字节保全核对失败，停止升级')
                records.append(dict(name=p.name,sha256=sha,size=p.stat().st_size))
        (folder/'manifest.json').write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding='utf8')
        database.init_db()


def main():
    p=argparse.ArgumentParser(description='一次性补建旧采集基线；须停服务及独立核对可信完整六包；不重建业务')
    p.add_argument('--unit',required=True)
    action=p.add_mutually_exclusive_group(required=True)
    action.add_argument('--status',action='store_true');action.add_argument('--preview',action='store_true');action.add_argument('--confirm',metavar='TOKEN')
    p.add_argument('--root');p.add_argument('--manifest',help='完整六包中流程卡目录/versions/下的目录manifest相对路径')
    p.add_argument('--sha256',help='独立可信保全清单中的目录manifest SHA256；hash本身不证明来源')
    p.add_argument('--actor');p.add_argument('--reason');p.add_argument('--acknowledged',action='store_true')
    args=p.parse_args()
    try:
        if not os.environ.get('CNC_CONFIG'): raise ValueError('必须显式设置本实例CNC_CONFIG')
        from backend.services import catalog_baseline_migration as svc
        from backend.maintenance import authority_lease,preserve_authority_bytes
        with authority_lease():
            preserve_authority_bytes()
            current=svc.status(args.unit)
        if args.status:
            result=current
        else:
            # A healthy completed authority never depends on old packet paths or
            # performs schema initialization/backup again, even on a new process.
            if current['state']=='completed':
                saved=current['receipt']
                if args.confirm and args.confirm!=saved['confirmation_token']: raise ValueError('已完成，确认凭据不符，禁止重复升级')
                if args.sha256 and args.sha256!=saved['manifest_sha256']: raise ValueError('已完成，禁止替换旧包')
                result=current
            else:
                if not all((args.root,args.manifest,args.sha256)): raise ValueError('首次升级须指定可信六包 --root、--manifest、--sha256')
                if args.preview:
                    prepare_schema()
                    result=svc.preview(args.root,args.manifest,args.sha256,args.unit)
                else:
                    result=svc.confirm(args.root,args.manifest,args.sha256,args.unit,args.confirm,args.actor,args.reason,args.acknowledged)
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
        return 1 if result.get('state')=='invalid' else 0
    except Exception as exc:
        print(json.dumps(dict(ok=False,error=str(exc)),ensure_ascii=False),file=sys.stderr)
        return 1


if __name__=='__main__':
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(encoding='utf8')
    sys.exit(main())
