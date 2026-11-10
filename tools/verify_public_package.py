"""Verify a fresh extracted package; use only on a disposable package copy.
SPDX-License-Identifier: AGPL-3.0-only
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import time
import urllib.request


def request(url, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=3) as response:
        return response.status, response.read()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('package', type=Path)
    parser.add_argument('--report', required=True, type=Path)
    args = parser.parse_args()
    root = args.package.resolve()
    if (root / 'instance').exists():
        raise ValueError('Verification requires a fresh disposable extraction with no instance directory.')
    manifest = json.loads((root / 'package-manifest.json').read_text(encoding='utf-8'))
    listed = [item['path'] for item in manifest]
    actual = {path.relative_to(root).as_posix() for path in root.rglob('*') if path.is_file()}
    if len(listed) != len(set(listed)) or actual != set(listed) | {'package-manifest.json'}:
        raise ValueError('Package contains missing, duplicate or unlisted files')
    for item in manifest:
        path = root / item['path']
        if not path.resolve().is_relative_to(root):
            raise ValueError('Manifest path escaped package')
        if hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
            raise ValueError('File checksum mismatch: ' + item['path'])
    spec = importlib.util.spec_from_file_location('setup_public', root / 'setup_public.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    configs = module.initialize(root)
    result = dict(files_verified=len(manifest), modules={}, scope='Startup, local HTTP, administrator login and empty-instance isolation; not full production workflow acceptance.')
    args.report.parent.mkdir(parents=True, exist_ok=True)
    try:
        for name, config_path in configs.items():
            cfg = json.loads(config_path.read_text(encoding='utf-8'))
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                cfg['port'] = probe.getsockname()[1]
            config_path.write_text(json.dumps(cfg), encoding='utf-8')
            interpreter = root / name / 'python' / 'python.exe'
            env = os.environ.copy()
            env['CNC_CONFIG'] = str(config_path)
            env['PYTHONNOUSERSITE'] = '1'
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            env.pop('CNC_BOOTSTRAP_ADMIN_PASSWORD', None)
            password = secrets.token_urlsafe(24)
            if name == 'ReportPanel':
                env['CNC_BOOTSTRAP_ADMIN_PASSWORD'] = password
            cmd = [str(interpreter), '-s', '-B', str(root / name / 'launch.py'), '--config', str(config_path), '--no-browser']
            adapter_cmd = [str(root / 'CardParser' / 'python' / 'python.exe'), '-s', '-B',
                           str(root / 'run_public.py'), name, '--check-config', '--no-browser']
            checked = subprocess.run(adapter_cmd, env=env, cwd=str(root), capture_output=True, timeout=60)
            if checked.returncode:
                raise RuntimeError(name + ' config check failed: ' + checked.stderr.decode('utf-8', errors='replace'))
            if list(Path(cfg['data_dir']).glob('*.db')):
                raise RuntimeError('Check-only unexpectedly created a database')
            log = args.report.parent / (name + '-startup.log')
            with log.open('wb') as output:
                process = subprocess.Popen(cmd, env=env, cwd=str(root / name), stdout=output, stderr=output,
                                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                try:
                    url = 'http://127.0.0.1:' + str(cfg['port'])
                    deadline = time.monotonic() + 40
                    while True:
                        if process.poll() is not None:
                            raise RuntimeError(name + ' exited before readiness; see ' + str(log))
                        try:
                            status, body = request(url + '/')
                            if status == 200 and b'<html' in body.lower():
                                break
                        except OSError:
                            pass
                        if time.monotonic() > deadline:
                            raise RuntimeError(name + ' did not become ready')
                        time.sleep(0.3)
                    if name in ('ReportPanel', 'Dashboard'):
                        _, body = request(url + '/api/health')
                        assert json.loads(body)['environment'] == 'development'
                    if name == 'CardParser':
                        _, body = request(url + '/api/defaults')
                        assert json.loads(body)['environment'] == 'development'
                    if name == 'ReportPanel':
                        _, body = request(url + '/api/login', {'username': 'admin', 'pwd': password})
                        data = json.loads(body)
                        assert data.get('ok') and data.get('role') == 'admin', 'Admin login did not succeed'
                        _, body = request(url + '/api/login', {'username': 'admin', 'pwd': 'wrong-password'})
                        assert json.loads(body).get('ok') is False
                    result['modules'][name] = dict(config_check='passed', http='passed', admin_login='passed' if name == 'ReportPanel' else 'not applicable')
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=10)
            print(name + ': PASS', flush=True)
        result['status'] = 'passed'
    except Exception as exc:
        result['status'] = 'failed'
        result['error'] = str(exc)
        raise
    finally:
        args.report.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
