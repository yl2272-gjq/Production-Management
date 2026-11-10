"""Lifetime service/maintenance exclusion for one local authority directory."""
import os
import hashlib
import json
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path
from backend.runtime_config import get_config, require_isolated_path

_GATE=threading.Lock()


def preserve_authority_bytes():
    """Caller holds the lease. Never open SQLite before preserving its group.

    Content-addressed raw snapshots do not initialize/migrate the authority and
    a byte-identical repeated maintenance command reuses the verified snapshot.
    """
    cfg=get_config();root=Path(require_isolated_path(cfg['data_dir'],cfg))
    files=sorted(p for p in root.iterdir() if p.is_file() and
                 (p.suffix=='.db' or p.name.endswith(('.db-wal','.db-shm','.db-journal'))))
    def sha(path):
        h=hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda:stream.read(1024*1024),b''):h.update(block)
        return h.hexdigest()
    records=[dict(name=p.name,size=p.stat().st_size,sha256=sha(p)) for p in files]
    if not records:return None
    body=json.dumps(records,ensure_ascii=False,sort_keys=True).encode('utf8')
    folder=Path(require_isolated_path(cfg['backup_dir'],cfg))/('raw-catalog-'+hashlib.sha256(body).hexdigest())
    folder.mkdir(parents=True,exist_ok=True)
    for src,item in zip(files,records):
        target=folder/src.name
        if not target.exists():shutil.copy2(src,target)
        if sha(target)!=item['sha256'] or sha(src)!=item['sha256']:
            raise ValueError('权威库DB/WAL/SHM字节保全不一致，停止维护并核查存储')
    manifest=folder/'manifest.json'
    if manifest.exists():
        if manifest.read_bytes()!=body:raise ValueError('已有原始保全清单损坏，停止维护')
    else:manifest.write_bytes(body)
    return str(folder)


@contextmanager
def authority_lease():
    # Non-reentrant even in one process: a maintenance caller must never borrow
    # a live service's lease. A file lock closes the port-check/startup window.
    if not _GATE.acquire(False): raise ValueError('本实例服务或维护正在运行，请停止服务后重试')
    stream=None;locked=False
    try:
        folder=Path(require_isolated_path(get_config()['data_dir'],get_config()))
        folder.mkdir(parents=True,exist_ok=True)
        # RP restore replaces the whole data directory. Keep the lease outside
        # that replaceable directory, keyed by its configured absolute location.
        name='.authority-'+hashlib.sha256(str(folder.resolve()).encode('utf8')).hexdigest()+'.lock'
        path=Path(require_isolated_path(str(folder.parent/name),get_config()))
        stream=path.open('a+b')
        if stream.seek(0,2)==0: stream.write(b'0');stream.flush()
        stream.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            raise ValueError('本实例服务或维护正在运行，请停止服务后重试') from None
        locked=True
        yield
    finally:
        if stream:
            if locked:
                stream.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(),fcntl.LOCK_UN)
            stream.close()
        _GATE.release()
