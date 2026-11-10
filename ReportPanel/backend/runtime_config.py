"""Explicit process configuration; test instances fail closed (Python 3.8+)."""
import argparse
import json
import os
import socket
from typing import Any, Dict

DEFAULT_PORT = 8767
MODULE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ConfigError(ValueError):
    pass


def _within(path, root):
    try:
        return os.path.commonpath((os.path.realpath(path), os.path.realpath(root))) == os.path.realpath(root)
    except ValueError:
        return False


def require_isolated_path(path, config):
    if config['env'] != 'production' and not _within(path, config['isolation_root']):
        raise ConfigError('路径不在隔离根内: %s' % path)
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
    if 'automatic_task_collection' in data and type(data['automatic_task_collection']) is not bool:
        raise ConfigError('automatic_task_collection 必须是布尔值')
    keys = ('env', 'host', 'port', 'data_dir', 'share_root', 'backup_dir',
            'upload_dir', 'output_dir', 'card_dir', 'publisher_instance_id')
    if any(k not in data for k in keys):
        raise ConfigError('配置缺少字段: %s' % ', '.join(k for k in keys if k not in data))
    if data['env'] not in ('production', 'test', 'development'):
        raise ConfigError('env 必须是 production/test/development')
    if data['host'] not in ('127.0.0.1', 'localhost', '0.0.0.0'):
        raise ConfigError('host 不支持')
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
    return data


def get_config():
    if 'CNC_CONFIG' in os.environ:
        path = os.environ['CNC_CONFIG']
        if not path:
            raise ConfigError('CNC_CONFIG 不能为空')
        return load_config(path)
    return {'env': 'production', 'host': '0.0.0.0', 'port': DEFAULT_PORT,
            'data_dir': os.path.join(MODULE_ROOT, 'data'),
            'share_root': os.path.join(MODULE_ROOT, 'share'),
            'backup_dir': os.path.join(MODULE_ROOT, 'backup'),
            'upload_dir': os.path.join(MODULE_ROOT, 'uploads'),
            'output_dir': os.path.join(MODULE_ROOT, 'output'),
            'card_dir': os.path.join(MODULE_ROOT, 'cards'),
            'publisher_instance_id': 'default-report'}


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


