"""Launch one bundled module against this package's isolated instance.

SPDX-License-Identifier: AGPL-3.0-only
"""
import argparse
from contextlib import closing
import getpass
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from setup_public import PORTS, initialize


def needs_admin(config):
    database = Path(config['data_dir']) / 'report.db'
    if not database.exists():
        return True
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone():
            return True
        return conn.execute("SELECT 1 FROM accounts WHERE role='admin'").fetchone() is None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('module', choices=PORTS)
    parser.add_argument('--check-config', action='store_true')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    if not (root / 'instance' / 'installation.json').exists():
        raise ValueError('Run 00-Setup.bat first. Existing data will not be reset.')
    configs = initialize(root)
    config = json.loads(configs[args.module].read_text(encoding='utf-8'))
    module = root / args.module
    executable = module / 'python' / 'python.exe'
    if not executable.is_file():
        raise ValueError('Bundled runtime missing. Use the complete Windows package.')
    env = os.environ.copy()
    env.pop('CNC_BOOTSTRAP_ADMIN_PASSWORD', None)
    env['CNC_CONFIG'] = str(configs[args.module])
    env['PYTHONNOUSERSITE'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    if args.module == 'ReportPanel' and not args.check_config and needs_admin(config):
        print('First startup: choose a password for username admin (at least 8 characters).')
        password = getpass.getpass('Password (hidden): ')
        if len(password) < 8 or password != getpass.getpass('Repeat password: '):
            raise ValueError('Passwords must match and contain at least 8 characters.')
        env['CNC_BOOTSTRAP_ADMIN_PASSWORD'] = password
    cmd = [str(executable), '-s', '-B', str(module / 'launch.py'), '--config', str(configs[args.module])]
    if args.check_config:
        cmd.append('--check-config')
    if args.no_browser:
        cmd.append('--no-browser')
    try:
        return subprocess.call(cmd, cwd=str(module), env=env)
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, sqlite3.Error) as exc:
        print('STARTUP ERROR: ' + str(exc))
        raise SystemExit(1)
