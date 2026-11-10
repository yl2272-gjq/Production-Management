"""Verified file copies and conservative rotation; never opens remote SQLite."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from uuid import uuid4


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):value.update(block)
    return value.hexdigest()


class MirrorCancelled(RuntimeError):pass


def check_cancel(cancel):
    if cancel and cancel():raise MirrorCancelled('镜像已停止')


def _stage(src,dest_dir,name,cancel=None):
    check_cancel(cancel)
    dest_dir=Path(dest_dir);dest_dir.mkdir(parents=True,exist_ok=True)
    expected=digest(src);tmp=dest_dir/('.tmp-'+uuid4().hex+'-'+name)
    try:
        check_cancel(cancel);shutil.copyfile(src,tmp);check_cancel(cancel)
        if digest(tmp)!=expected:raise OSError('NAS 读回校验不一致')
        return tmp,expected
    except BaseException:
        if tmp.exists():tmp.unlink()
        raise


def atomic_put(src,dest_dir,name,cancel=None):
    tmp,expected=_stage(src,dest_dir,name,cancel)
    try:check_cancel(cancel);os.replace(tmp,Path(dest_dir)/name)
    finally:
        if tmp.exists():tmp.unlink()
    return expected


def _json_put(value,dest_dir,name,cancel=None):
    with tempfile.TemporaryDirectory() as folder:
        src=Path(folder)/'meta.json';src.write_text(json.dumps(value,ensure_ascii=False),encoding='utf8')
        atomic_put(src,dest_dir,name,cancel)


def rotate_latest(dest_dir,src,latest,previous,meta,cancel=None):
    dest_dir=Path(dest_dir)
    staged,expected=_stage(src,dest_dir,latest,cancel)
    current,old=dest_dir/latest,dest_dir/previous
    current_meta,old_meta=current.with_suffix('.json'),old.with_suffix('.json')
    try:
        check_cancel(cancel)
        saved=json.loads(current_meta.read_text(encoding='utf8')) if current_meta.exists() else {}
        actual=digest(current) if current.exists() else None
        same_content=meta.get('content_sha256') and meta['content_sha256']==saved.get('content_sha256') and actual==saved.get('sha256')
        if actual==expected or same_content:
            result=dict(meta,sha256=actual)
            _json_put(result,dest_dir,current_meta.name,cancel)
            return result
        if current.exists():
            # os.replace removes only the older previous; current remains until replacement.
            check_cancel(cancel);os.replace(current,old)
            if current_meta.exists():check_cancel(cancel);os.replace(current_meta,old_meta)
        check_cancel(cancel);os.replace(staged,current)
        result=dict(meta,sha256=expected)
        _json_put(result,dest_dir,current_meta.name,cancel)
        return result
    finally:
        if staged.exists():staged.unlink()


def clean_temp(dest_dir,cancel=None):
    root=Path(dest_dir);removed=[]
    if root.exists():
        for path in root.glob('.tmp-*'):
            check_cancel(cancel)
            if path.is_file():path.unlink();removed.append(path.name)
    return removed


def prune_daily(dest_dir,keep=7,cancel=None):
    root=Path(dest_dir)
    files=sorted(p for p in root.glob('scheduler_daily_*.db') if re.fullmatch(r'scheduler_daily_\d{4}-\d{2}-\d{2}\.db',p.name))
    # Check all survivors before deleting any prior recovery point.
    for path in files[-keep:]:
        check_cancel(cancel)
        checksum=Path(str(path)+'.sha256')
        if not checksum.is_file() or checksum.read_text(encoding='utf8').strip()!=digest(path):
            raise OSError('每日完整库 SHA256 校验失败：'+path.name)
    removed=[]
    for path in files[:-keep]:
        check_cancel(cancel)
        path.unlink();removed.append(path.name)
        checksum=Path(str(path)+'.sha256')
        if checksum.exists():checksum.unlink()
    return removed
