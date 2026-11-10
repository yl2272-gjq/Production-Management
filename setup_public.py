"""Create isolated evaluation configurations; never overwrite an existing instance.

SPDX-License-Identifier: AGPL-3.0-only
"""
import json
from pathlib import Path
import uuid

PORTS = {'CardParser': 18766, 'PlanningPanel': 18001, 'ReportPanel': 18767, 'Dashboard': 18000}


def initialize(package_root):
    root = Path(package_root).resolve()
    instance = root / 'instance'
    paths = {name: instance / 'config' / (name + '.json') for name in PORTS}
    marker = instance / 'installation.json'
    if instance.exists():
        if instance.is_symlink() or instance.resolve() != instance:
            raise ValueError('Instance directory must not be a link or junction.')
        try:
            saved = json.loads(marker.read_text(encoding='utf-8'))
            if saved['package_root'] != str(root):
                raise ValueError('Package was moved after setup. Restore its original location before starting.')
            for name, path in paths.items():
                cfg = json.loads(path.read_text(encoding='utf-8'))
                if cfg['publisher_instance_id'] != saved['identities'][name]:
                    raise ValueError('Instance identity changed; do not reset it automatically.')
                if cfg['isolation_root'] != str(instance) or cfg['env'] != 'development' or cfg['host'] != '127.0.0.1':
                    raise ValueError('This launcher requires the isolated loopback evaluation configuration.')
                for key in ('data_dir', 'share_root', 'backup_dir', 'upload_dir', 'output_dir', 'card_dir', 'temp_dir', 'originals_dir'):
                    if not Path(cfg[key]).resolve().is_relative_to(instance):
                        raise ValueError('Configured storage is outside this instance: ' + key)
        except (OSError, KeyError, json.JSONDecodeError) as exc:
            raise ValueError('Incomplete instance configuration. Preserve the directory and restore the configuration; setup will not overwrite it.') from exc
        return paths

    instance.mkdir()
    (instance / 'config').mkdir()
    identities = {}
    for name, port in PORTS.items():
        base = instance / name
        cfg = dict(env='development', host='127.0.0.1', port=port,
                   isolation_root=str(instance), publisher_instance_id=str(uuid.uuid4()))
        for key, leaf in (('data_dir', 'data'), ('backup_dir', 'backup'), ('upload_dir', 'uploads'),
                          ('output_dir', 'output'), ('card_dir', 'cards'), ('temp_dir', 'temp'),
                          ('originals_dir', 'data/originals')):
            path = base / leaf
            path.mkdir(parents=True, exist_ok=True)
            cfg[key] = str(path)
        cfg['share_root'] = str(instance / 'share')
        (instance / 'share').mkdir(exist_ok=True)
        cfg['automatic_task_collection'] = False
        cfg['auto_collect_seconds'] = 0
        paths[name].write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')
        identities[name] = cfg['publisher_instance_id']
    marker.write_text(json.dumps(dict(package_root=str(root), identities=identities), indent=2) + '\n', encoding='utf-8')
    return paths


if __name__ == '__main__':
    try:
        configs = initialize(Path(__file__).resolve().parent)
        print('Setup complete. Existing configuration and data are preserved.')
        for name, path in configs.items():
            print(name + ': ' + str(path))
        print('Use the numbered Start files. Keep the service windows open; Ctrl+C stops a service.')
    except (ValueError, OSError) as exc:
        print('SETUP ERROR: ' + str(exc))
        raise SystemExit(1)
