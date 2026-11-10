"""Explicit process configuration; test instances fail closed (Python 3.8+)."""
import argparse
import json
import os
import socket
import re
from typing import Any, Dict

DEFAULT_PORT = 8000
MODULE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ConfigError(ValueError):
    pass


def _within(path, root):
    try:
        return os.path.commonpath((os.path.realpath(path), os.path.realpath(root))) == os.path.realpath(root)
    except ValueError:
        return False


def require_isolated_path(path, config):
    if not isinstance(path,str) or not path or not os.path.isabs(path):raise ConfigError('必须提供绝对路径')
    if config['env'] != 'production' and not _within(path, config['isolation_root']):
        raise ConfigError('路径不在隔离根内: %s' % path)
    if config['env']=='production':
        roots=config.get('allowed_source_roots',[config['share_root'],config['backup_dir']])
        if not any(_within(path,root) for root in roots):raise ConfigError('来源路径不在配置授权根内')
    if ':' in os.path.splitdrive(path)[1]:raise ConfigError('不支持文件流路径')
    return os.path.abspath(path)


def load_config(path: str) -> Dict[str, Any]:
    """Read a complete JSON configuration; never substitute defaults on failure."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError, UnicodeError) as exc:
        raise ConfigError('CNC_CONFIG 无法读取: %s' % exc)
    if not isinstance(data, dict):
        raise ConfigError('配置必须是 JSON 对象')
    keys = ('env', 'host', 'port', 'data_dir', 'share_root', 'backup_dir',
            'upload_dir', 'output_dir', 'card_dir', 'publisher_instance_id')
    if any(k not in data for k in keys):
        raise ConfigError('配置缺少字段: %s' % ', '.join(k for k in keys if k not in data))
    if data['env'] not in ('production', 'test', 'development'):
        raise ConfigError('env 必须是 production/test/development')
    if data['host'] not in ('127.0.0.1', 'localhost', '0.0.0.0'):
        raise ConfigError('host 不支持')
    if type(data.get('remote_readonly',False)) is not bool:raise ConfigError('remote_readonly必须为布尔值')
    if data['host']=='0.0.0.0' and not data.get('remote_readonly',False):raise ConfigError('远程监听必须显式启用remote_readonly')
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
    if 'allowed_source_roots' in data:
        roots=data['allowed_source_roots']
        if not isinstance(roots,list) or not roots:raise ConfigError('allowed_source_roots必须为非空绝对路径列表')
        for root in roots:
            if not isinstance(root,str) or not os.path.isabs(root):raise ConfigError('来源授权根必须为绝对路径')
            if data['env']!='production':require_isolated_path(root,data)
    seconds = data.get('auto_collect_seconds', 0)
    if type(seconds) is not int or not (seconds == 0 or 30 <= seconds <= 3600):
        raise ConfigError('auto_collect_seconds 必须是 0 或 30..3600 的整数')
    full_verify = data.get('full_verify_at', '03:00')
    if not isinstance(full_verify, str) or re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', full_verify) is None:
        raise ConfigError('full_verify_at 必须是 HH:MM')
    data.update(auto_collect_seconds=seconds, full_verify_at=full_verify)
    hosts=data.get('display_hosts',[])
    if not isinstance(hosts,list) or any(not isinstance(h,str) or not h or any(c in h for c in '/\\:@?# \r\n') for h in hosts):
        raise ConfigError('display_hosts必须为无端口的主机名/IP列表')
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
            'publisher_instance_id': 'default-dashboard'}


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


