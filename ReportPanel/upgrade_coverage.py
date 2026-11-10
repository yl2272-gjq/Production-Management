"""Local maintenance entry. Stop the service; use its own Python with -s and CNC_CONFIG."""
import argparse
import json
import os
import socket
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parent))


def main():
    parser=argparse.ArgumentParser(description='受控接回本发布者V1覆盖；不会发布或重建业务记录')
    parser.add_argument('--root',required=True,help='人工核实来源的旧包完整保全根')
    parser.add_argument('--manifest',required=True)
    parser.add_argument('--sha256',required=True,help='从可信保全清单核对的manifest hash；hash本身不证明来源')
    parser.add_argument('--unit',required=True)
    action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--preview',action='store_true');action.add_argument('--confirm',metavar='TOKEN')
    parser.add_argument('--actor');parser.add_argument('--reason');parser.add_argument('--acknowledged',action='store_true')
    args=parser.parse_args()
    try:
        if not os.environ.get('CNC_CONFIG'):raise ValueError('必须显式设置本实例CNC_CONFIG')
        from backend.runtime_config import get_config
        cfg=get_config()
        with socket.socket() as probe:
            probe.settimeout(.3)
            if probe.connect_ex(('127.0.0.1',cfg['port']))==0:raise ValueError('请停止本实例服务及后台发布，再运行受控升级')
        from backend import database
        from backend.services import coverage_migration as service
        database.init_db()
        if args.preview:
            result=service.preview(args.root,args.manifest,args.sha256,args.unit)
        else:
            # Keep a complete authority recovery point before any adoption. The
            # immutable migration receipt makes repeat confirmation a read-only replay.
            with database.get_db('report') as con:saved=service.setting(con,'coverage_migration:'+args.unit)
            if not saved:
                preview=service.preview(args.root,args.manifest,args.sha256,args.unit)
                if preview['token']!=args.confirm:raise ValueError('预览已变化，请重新核对')
                if not args.acknowledged or not args.actor or not args.reason:raise ValueError('必须填写核查人、原因并明确确认')
                from backend.services.restore import create_recovery_package
                target=Path(cfg['backup_dir'])/('before-coverage-'+uuid4().hex+'.zip')
                create_recovery_package(str(target))
            result=service.confirm(args.root,args.manifest,args.sha256,args.unit,args.confirm,args.actor,args.reason,args.acknowledged)
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps(dict(ok=False,error=str(exc)),ensure_ascii=False),file=sys.stderr)
        return 1


if __name__=='__main__':
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(encoding='utf8')
    sys.exit(main())
