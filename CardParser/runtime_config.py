"""Explicit process configuration; test instances fail closed (Python 3.8+)."""
import argparse
import json
import os
import socket
from typing import Any, Dict

DEFAULT_PORT = 8766
MODULE_ROOT = os.path.dirname(os.path.abspath(__file__))


class ConfigError(ValueError):
    pass


def _within(path, root):
    try:
        return os.path.commonpath((os.path.realpath(path), os.path.realpath(root))) == os.path.realpath(root)
    except ValueError:
        return False


def require_isolated_path(path, config):
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        raise ConfigError('必须提供绝对路径')
    if config['env'] != 'production' and not _within(path, config['isolation_root']):
        raise ConfigError('路径不在隔离根内: %s' % path)
    if config['env'] == 'production':
        roots=[config[k] for k in ('data_dir','share_root','backup_dir','upload_dir','output_dir','card_dir')]
        roots += config.get('allowed_read_roots',[]) + config.get('allowed_write_roots',[])
        if config.get('backup_mirror_dir'):roots.append(config['backup_mirror_dir'])
        if not any(_within(path,root) for root in roots):
            raise ConfigError('路径不在配置授权根内')
    return os.path.abspath(path)


def require_access_path(path, config, mode='read'):
    """HTTP/CLI input and output privileges, in addition to test isolation."""
    path=require_isolated_path(path,config)
    key='allowed_read_roots' if mode=='read' else 'allowed_write_roots'
    defaults=([config['card_dir'],config['upload_dir'],config['backup_dir'],config['data_dir']]
              if mode=='read' else [config['output_dir'],config['backup_dir']])
    if config['env'] != 'production': defaults=[config['isolation_root']]
    if not any(_within(path,root) for root in config.get(key,defaults)):
        raise ConfigError('路径不在配置授权的%s根内' % ('读取' if mode=='read' else '写入'))
    # Windows alternate data streams must never become file destinations.
    if ':' in os.path.splitdrive(path)[1]: raise ConfigError('不支持文件流路径')
    if mode=='write' and os.path.exists(path) and os.stat(path).st_nlink>1:
        raise ConfigError('写入目标不能是多链接文件')
    return path


def require_registry_path(path, config):
    path=require_isolated_path(path,config)
    if config['env']=='production' and not _within(path,config['data_dir']):
        raise ConfigError('登记库只能位于配置data_dir内')
    if os.path.exists(path) and os.stat(path).st_nlink>1:raise ConfigError('登记库不能是多链接文件')
    return path


def require_output_directory(path, config):
    path=require_access_path(path,config,'write')
    for name in ('流程卡草稿.json','报工映射.json','导入报告.md'):
        require_access_path(os.path.join(path,name),config,'write')
    return path


def load_config(path: str) -> Dict[str, Any]:
    """Read a complete JSON configuration; never substitute defaults on failure."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError, UnicodeError) as exc:
        raise ConfigError('CNC_CONFIG 无法读取: %s' % exc)
    if not isinstance(data, dict):
        raise ConfigError('配置必须是 JSON 对象')
    bindings=data.get('task_receivers',{})
    if (not isinstance(bindings,dict) or set(bindings)-{'ReportPanel','PlanningPanel'} or
            any(not isinstance(value,str) or not value.strip() for value in bindings.values())):
        raise ConfigError('task_receivers 必须绑定报工/排产接收端实例身份')
    keys = ('env', 'host', 'port', 'data_dir', 'share_root', 'backup_dir',
            'upload_dir', 'output_dir', 'card_dir', 'publisher_instance_id')
    if any(k not in data for k in keys):
        raise ConfigError('配置缺少字段: %s' % ', '.join(k for k in keys if k not in data))
    if data['env'] not in ('production', 'test', 'development'):
        raise ConfigError('env 必须是 production/test/development')
    if data['host'] not in ('127.0.0.1', 'localhost'):
        raise ConfigError('解析管理仅允许本机回环host')
    if isinstance(data['port'], bool) or not isinstance(data['port'], int) or not 1 <= data['port'] <= 65535:
        raise ConfigError('port 必须是 1..65535 的整数')
    for key in ('data_dir', 'share_root', 'backup_dir', 'upload_dir', 'output_dir', 'card_dir'):
        value = data[key]
        if not isinstance(value, str) or not os.path.isabs(value):
            raise ConfigError('%s 必须是绝对路径' % key)
        data[key] = os.path.abspath(value)
    storage = [data[key] for key in ('data_dir', 'share_root', 'backup_dir')]
    for i, directory in enumerate(storage):
        if any(_within(directory, other) or _within(other, directory) for other in storage[i + 1:]):
            raise ConfigError('data_dir/share_root/backup_dir 必须相互独立')
    if not isinstance(data['publisher_instance_id'], str) or not data['publisher_instance_id']:
        raise ConfigError('publisher_instance_id 不能为空')
    if data['env'] != 'production':
        root = data.get('isolation_root')
        if not isinstance(root, str) or not os.path.isabs(root):
            raise ConfigError('测试/开发配置必须提供绝对 isolation_root')
        root = os.path.abspath(root)
        workspace = os.path.dirname(MODULE_ROOT)
        module_roots = [os.path.join(workspace, name) for name in
                        ('CardParser', 'PlanningPanel', 'ReportPanel', 'Dashboard')]
        if any(_within(root, module) or _within(module, root) for module in module_roots):
            raise ConfigError('隔离根不能包含或位于现有模块工作目录')
        data['isolation_root'] = root
        require_isolated_path(path, data)
        for key in ('data_dir', 'share_root', 'backup_dir', 'upload_dir', 'output_dir', 'card_dir'):
            require_isolated_path(data[key], data)
    for key in ('allowed_read_roots','allowed_write_roots'):
        if key in data:
            if not isinstance(data[key],list) or not data[key]:raise ConfigError(key+'必须是非空绝对路径列表')
            for root in data[key]:
                if not isinstance(root,str) or not os.path.isabs(root):raise ConfigError(key+'必须是绝对路径列表')
                if data['env']!='production':require_isolated_path(root,data)
    if 'backup_mirror_dir' in data:
        mirror=data['backup_mirror_dir']
        if not isinstance(mirror,str) or not os.path.isabs(mirror):raise ConfigError('backup_mirror_dir必须为绝对路径')
        if data['env']!='production':require_isolated_path(mirror,data)
    for key in ('version_keep','daily_backup_keep','event_backup_keep','safety_backup_keep'):
        if key in data and (type(data[key]) is not int or data[key]<1):raise ConfigError(key+'必须为正整数')
    if 'version_grace_hours' in data and (type(data['version_grace_hours']) not in (int,float) or data['version_grace_hours']<24):raise ConfigError('version_grace_hours至少24小时')
    if 'catalog_v2' in data and type(data['catalog_v2']) is not bool:raise ConfigError('catalog_v2必须为布尔值')
    if 'catalog_v2_consumers' in data:
        consumers=data['catalog_v2_consumers']
        if not isinstance(consumers,dict) or any(k not in ('PlanningPanel','ReportPanel','Dashboard') or type(v) is not bool for k,v in consumers.items()):raise ConfigError('catalog_v2_consumers须为三个消费者的布尔能力确认')
    return data


def get_config():
    if 'CNC_CONFIG' in os.environ:
        path = os.environ['CNC_CONFIG']
        if not path:
            raise ConfigError('CNC_CONFIG 不能为空')
        return load_config(path)
    return {'env': 'production', 'host': '127.0.0.1', 'port': DEFAULT_PORT,
            'data_dir': os.path.join(MODULE_ROOT, 'data'),
            'share_root': os.path.join(MODULE_ROOT, 'share'),
            'backup_dir': os.path.join(MODULE_ROOT, 'backup'),
            'upload_dir': os.path.join(MODULE_ROOT, 'uploads'),
            'output_dir': os.path.join(MODULE_ROOT, 'output'),
            'card_dir': os.path.join(MODULE_ROOT, 'cards'),
            'publisher_instance_id': 'default-cardparser'}


def check_port(host, port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((host, port))
    except OSError as exc:
        raise ConfigError('端口 %s:%s 已占用或不可用，请调整 CNC_CONFIG: %s' % (host, port, exc))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('host', 'port', 'check-port', 'env'))
    args = parser.parse_args()
    config = get_config()
    if args.action == 'check-port':
        check_port(config['host'], config['port'])
    else:
        print(config[args.action])


if __name__ == '__main__':
    try:
        main()
    except ConfigError as exc:
        raise SystemExit(str(exc))

