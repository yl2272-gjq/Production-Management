"""Verified file copies and conservative rotation; never opens remote SQLite."""
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from uuid import uuid4


def is_file_in_use(exc):
    """Only the platform's PermissionError sharing/access-denied cases retry."""
    if not isinstance(exc,PermissionError):return False
    if os.name=='nt':return getattr(exc,'winerror',None) in (5,32)
    return exc.errno==errno.EACCES


def digest(path):
    value=hashlib.sha256()
    try:
        with Path(path).open('rb') as stream:
            for block in iter(lambda:stream.read(1024*1024),b''):value.update(block)
    except PermissionError as exc:
        if os.name=='nt' and getattr(exc,'winerror',None) is None:
            # CRT open() loses the native sharing error. Probe through Win32 so
            # the strict winerror 5/32 classifier can use the actual error.
            import ctypes
            from ctypes import wintypes
            kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            create=kernel.CreateFileW
            create.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
            create.restype=wintypes.HANDLE
            handle=create(str(path),0x80000000,7,None,3,0,None)
            if handle==wintypes.HANDLE(-1).value:raise ctypes.WinError(ctypes.get_last_error())
            kernel.CloseHandle.argtypes=[wintypes.HANDLE]
            kernel.CloseHandle(handle)
        raise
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
    journal=dest_dir/'.ledger-rotation.json'
    known_sha=None
    try:
        check_cancel(cancel)
        # A durable intent survives the gap between the two renames. Repair
        # the previous sidecar from verified bytes before attempting a new rotation.
        if journal.exists():
            intent=json.loads(journal.read_text(encoding='utf8'))
            target=intent.pop('_target',None)
            if target and current.exists() and digest(current)==target['sha256']:
                _json_put(target,dest_dir,current_meta.name,cancel)
            if old.exists() and digest(old)==intent.get('sha256'):
                _json_put(intent,dest_dir,old_meta.name,cancel)
        if old.exists():
            actual_old=digest(old)
            previous_saved=json.loads(old_meta.read_text(encoding='utf8')) if old_meta.exists() else {}
            if previous_saved.get('sha256')!=actual_old:
                # Legacy interrupted rotations have no reliable revision proof.
                _json_put(dict(sha256=actual_old,revision=None,unavailable=True,
                               reason='上一版元数据不匹配，修订号不可核验'),dest_dir,old_meta.name,cancel)

        saved=json.loads(current_meta.read_text(encoding='utf8')) if current_meta.exists() else {}
        known_sha=saved.get('sha256') if current.exists() else None
        actual=digest(current) if current.exists() else None
        if actual is not None:known_sha=actual
        same_content=meta.get('epoch')==saved.get('epoch') and meta.get('content_sha256') and meta['content_sha256']==saved.get('content_sha256') and actual==saved.get('sha256')
        if (actual==expected and meta.get('epoch')==saved.get('epoch')) or same_content:
            result=dict(meta,sha256=actual)
            _json_put(result,dest_dir,current_meta.name,cancel)
            if journal.exists():check_cancel(cancel);journal.unlink()
            return result
        if current.exists():
            # os.replace removes only the older previous; current remains until replacement.
            intent=dict(saved,sha256=actual)
            if saved.get('sha256')!=actual:
                intent.update(revision=None,unavailable=True,reason='台账已被外部修改，修订号不可核验')
            _json_put(dict(intent,_target=dict(meta,sha256=expected)),dest_dir,journal.name,cancel)
            check_cancel(cancel);os.replace(current,old)
            if current_meta.exists():check_cancel(cancel);os.replace(current_meta,old_meta)
            _json_put(intent,dest_dir,old_meta.name,cancel)
        check_cancel(cancel);os.replace(staged,current)
        known_sha=expected
        result=dict(meta,sha256=expected)
        _json_put(result,dest_dir,current_meta.name,cancel)
        if journal.exists():check_cancel(cancel);journal.unlink()
        return result
    except OSError as exc:
        if is_file_in_use(exc) and known_sha is not None:exc.ledger_sha256=known_sha
        raise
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
