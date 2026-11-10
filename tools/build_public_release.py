"""Build an isolated Windows evaluation archive from explicitly selected folders.
SPDX-License-Identifier: AGPL-3.0-only
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import zipfile

MODULES = ('CardParser', 'PlanningPanel', 'ReportPanel', 'Dashboard')
SKIP = {'.git', '__pycache__', '.pytest_cache', 'instance', 'dist'}
ROOT_FILES = {'LICENSE', 'NOTICE', 'README.md', 'INSTALL.md', 'THIRD_PARTY_NOTICES.md',
              'SOURCE_AVAILABILITY.md', 'RELEASE_NOTES.md', '.gitignore',
              'source-manifest.json', 'dependency-inventory.json', 'setup_public.py', 'run_public.py',
              '00-Setup.bat', '01-Start-CardParser.bat', '02-Start-PlanningPanel.bat',
              '03-Start-ReportPanel.bat', '04-Start-Dashboard.bat'}


def archive_path(output):
    return Path(str(output) + '.zip')


def source_files(source):
    selected = []
    for path in source.rglob('*'):
        relative = path.relative_to(source)
        parts = relative.parts
        if not path.is_file() or any(part in SKIP for part in parts):
            continue
        allowed = len(parts) == 1 and path.name in ROOT_FILES
        if parts[0] in ('tests', 'tools') and path.suffix == '.py':
            allowed = True
        if parts[0] == 'config-samples' and len(parts) == 2 and path.name in {m + '.json' for m in MODULES}:
            allowed = True
        if parts[0] in MODULES:
            allowed = (len(parts) == 2 and (path.suffix == '.py' or path.name in
                       ('requirements.txt', 'requirements-dev.txt', 'start.bat', 'start.sh', 'pytest.ini')))
            if len(parts) >= 3 and parts[1] in ('backend', 'frontend', 'web'):
                allowed = path.suffix in ('.py', '.js', '.css', '.html', '.svg') and not any(
                    part in ('data', 'uploads', 'backup', 'backups', 'output', 'config') for part in parts[2:-1])
        if allowed:
            if path.is_symlink() or not path.resolve().is_relative_to(source):
                raise ValueError('Linked source file: ' + str(relative))
            selected.append((path, relative))
    return selected


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime-root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1]
    output = args.output.resolve()
    if output.exists() or archive_path(output).exists():
        raise ValueError('Output already exists; choose a new directory.')
    if output == source or source in output.parents:
        raise ValueError('Output must be outside the source tree.')
    files = source_files(source)
    for module in MODULES:
        runtime = (args.runtime_root / module / 'python').resolve()
        if not (runtime / 'python.exe').is_file() or not (runtime / 'LICENSE.txt').is_file():
            raise ValueError('Incomplete runtime: ' + module)
        for path in runtime.rglob('*'):
            relative = path.relative_to(runtime)
            if path.is_file() and not any(part in SKIP for part in relative.parts) and path.suffix != '.pyc':
                if path.is_symlink() or not path.resolve().is_relative_to(runtime):
                    raise ValueError('Linked runtime file: ' + str(relative))
                files.append((path, Path(module) / 'python' / relative))
    output.mkdir(parents=True)
    manifest = []
    for path, relative in files:
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        manifest.append(dict(path=relative.as_posix(), bytes=target.stat().st_size, sha256=digest(target)))
    (output / 'package-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    archive = archive_path(output)
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for path in output.rglob('*'):
            if path.is_file():
                z.write(path, output.name + '/' + path.relative_to(output).as_posix())
    archive.with_suffix('.zip.sha256').write_text(digest(archive) + '  ' + archive.name + '\n', encoding='ascii')
    print(json.dumps(dict(archive=str(archive), files=len(manifest), bytes=archive.stat().st_size)))


if __name__ == '__main__':
    main()
