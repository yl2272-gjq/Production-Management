"""Module-local Windows delivery launcher; generated/copied into each module."""
import argparse
import importlib
import importlib.metadata
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import site
import sys

BASE = Path(__file__).resolve().parent
MODULE = BASE.name
DEPENDENCIES = {
    'CardParser': ('pymupdf','xlrd','olefile','zxingcpp','numpy','PIL','openpyxl','et_xmlfile'),
    'PlanningPanel': ('fastapi','uvicorn','openpyxl','multipart','apscheduler'),
    'ReportPanel': ('fastapi','pydantic','uvicorn'),
    'Dashboard': ('fastapi','uvicorn','apscheduler'),
}
DISTRIBUTIONS = {'zxingcpp':'zxing-cpp','PIL':'Pillow','et_xmlfile':'et-xmlfile','multipart':'python-multipart'}


def runtime_inventory():
    controlled = (BASE/'python/Lib/site-packages').resolve()
    if site.ENABLE_USER_SITE:
        raise ValueError('用户site未隔离；请用随包start.bat或python.exe -s launch.py')
    packages = {}
    for name in DEPENDENCIES[MODULE]:
        try:
            package = importlib.import_module(name)
            location = Path(package.__file__).resolve()
            if controlled not in location.parents:
                raise ValueError('outside controlled runtime')
            packages[name] = dict(path=str(location),version=importlib.metadata.version(DISTRIBUTIONS.get(name,name)))
        except Exception:
            raise ValueError('OFFLINE_DEPENDENCY: %s 不可用或不来自随包目录；保留数据，重新解压完整离线包，或按手册用本模块python/wheels修复后重跑 --check-config' % name)
    return dict(python=sys.version.split()[0],executable=str(Path(sys.executable).resolve()),user_site=bool(site.ENABLE_USER_SITE),packages=packages)


def main(argv=None):
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(encoding='utf8')
    parser=argparse.ArgumentParser(description=MODULE+' controlled launcher')
    parser.add_argument('--config')
    parser.add_argument('--check-config',action='store_true')
    parser.add_argument('--no-browser',action='store_true',help='保持前台运行，不自动打开浏览器')
    args=parser.parse_args(argv)
    try:
        path=args.config or os.environ.get('CNC_CONFIG')
        if not path:raise ValueError('必须通过 --config 或 CNC_CONFIG 指定完整配置')
        os.environ['CNC_CONFIG']=str(Path(path).resolve())
        os.environ['PYTHONNOUSERSITE']='1'
        os.environ['PYTHONDONTWRITEBYTECODE']='1'
        sys.dont_write_bytecode=True
        sys.path.insert(0,str(BASE))
        os.chdir(str(BASE))
        config_api=importlib.import_module('runtime_config' if MODULE=='CardParser' else 'backend.runtime_config')
        cfg=config_api.get_config()
        print('CNC_LISTEN=%s:%s' % (cfg['host'],cfg['port']),flush=True)
        config_api.check_port(cfg['host'],cfg['port'])
        inventory=runtime_inventory()
        print('CNC_RUNTIME='+json.dumps(inventory,ensure_ascii=False),flush=True)
        temp=cfg.get('temp_dir')
        if not isinstance(temp,str) or not os.path.isabs(temp):raise ValueError('CNC_CONFIG 缺显式temp_dir')
        if cfg['env']!='production':config_api.require_isolated_path(temp,cfg)
        if args.check_config:return 0
        Path(temp).mkdir(parents=True,exist_ok=True)
        for key in ('TEMP','TMP','TMPDIR'):os.environ[key]=temp
        logs=Path(cfg['data_dir'])/'logs';logs.mkdir(parents=True,exist_ok=True)
        handler=RotatingFileHandler(str(logs/'service.log'),maxBytes=1024*1024,backupCount=3,encoding='utf8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logging.basicConfig(level=logging.INFO,handlers=[handler])
        logging.info('Starting %s Python %s listen %s:%s',MODULE,inventory['python'],cfg['host'],cfg['port'])
        print('CNC_LOG='+str(logs),flush=True)
        if not args.no_browser:
            import webbrowser
            webbrowser.open('http://127.0.0.1:'+str(cfg['port']))
        if MODULE=='CardParser':
            from web.server import run
            run(cfg['port'],open_browser=False)
        else:
            import uvicorn
            uvicorn.run('backend.main:app',host=cfg['host'],port=cfg['port'],proxy_headers=False,access_log=False,log_config=None)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        # Config and dependency failures precede product imports. Never dump env/body/headers.
        message=str(exc) if isinstance(exc,ValueError) else '启动失败（%s）；检查配置、目录权限和离线依赖，保留data_dir/logs' % type(exc).__name__
        print('CNC_CONFIG/STARTUP: '+message,file=sys.stderr)
        return 1


if __name__=='__main__':
    raise SystemExit(main())
