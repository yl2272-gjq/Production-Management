"""SQLite connections and validated copy activation for the single local service."""
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Optional
from uuid import uuid4

from backend.runtime_config import get_config as get_runtime_config, require_isolated_path
from backend.services import migrations

_RUNTIME = get_runtime_config() if 'CNC_CONFIG' in os.environ else None
DB_DIR = _RUNTIME['data_dir'] if _RUNTIME else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
DB_PATH = os.path.join(DB_DIR, 'scheduler.db')

# Hold across the entire connection lifetime, including backup jobs.
DATABASE_LOCK = threading.RLock()
_ACTIVATION_LOCK = threading.RLock()
_ACTIVATION_DEPTH = threading.local()


@contextmanager
def activation_lock():
    """Coordinate restore and final plan-pointer commit, before DATABASE_LOCK.

    Ordinary business reads/writes do not acquire this independent mutex.
    The file lock also protects multiple local processes using this database.
    """
    with _ACTIVATION_LOCK:
        depth=getattr(_ACTIVATION_DEPTH,'value',0)
        if depth:
            _ACTIVATION_DEPTH.value=depth+1
            try:yield
            finally:_ACTIVATION_DEPTH.value=depth
            return
        path=Path(DB_PATH+'.activation.lock');path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('a+b') as stream:
            stream.seek(0);stream.write(b'0');stream.flush();stream.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(stream.fileno(),msvcrt.LK_LOCK,1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(),fcntl.LOCK_EX)
            _ACTIVATION_DEPTH.value=1
            try:yield
            finally:
                _ACTIVATION_DEPTH.value=0;stream.seek(0)
                if os.name=='nt':msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
                else:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)


def serialized(function):
    @wraps(function)
    def protected(*args, **kwargs):
        with DATABASE_LOCK:
            return function(*args, **kwargs)
    return protected


def get_db_path() -> str:
    return DB_PATH


def _storage_path(path):
    if _RUNTIME:
        require_isolated_path(str(path), _RUNTIME)
    return Path(path).resolve()


def _prepare_for_use(path):
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
    with Path(path).open('r+b') as file:
        os.fsync(file.fileno())


def _checkpoint_current():
    """All managed connections have closed; refuse activation if outside users are busy."""
    if not os.path.isfile(DB_PATH):
        return
    with closing(sqlite3.connect(DB_PATH, timeout=5)) as conn:
        conn.execute('PRAGMA locking_mode=EXCLUSIVE')
        conn.execute('BEGIN EXCLUSIVE')
        conn.commit()
        result = conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if result and result[0]:
            raise migrations.MigrationError('当前数据库仍被其他连接使用，请关闭后重试')
    wal = Path(DB_PATH + '-wal')
    if wal.exists() and wal.stat().st_size:
        raise migrations.MigrationError('当前数据库WAL未清空，取消切换')
    for suffix in ('-wal','-shm'):
        sidecar = Path(DB_PATH + suffix)
        if sidecar.exists():
            sidecar.unlink()


def _replace_database(staged, current):
    # Same-volume atomic replacement. All fallible initialization precedes it.
    os.replace(str(staged), str(current))


def activate_copy(source_path, safety_directory):
    with activation_lock():return _activate_copy(source_path,safety_directory)


@serialized
def _activate_copy(source_path, safety_directory):
    """Back up committed data; migrate/validate a private copy; atomically activate it."""
    current = _storage_path(DB_PATH)
    source = _storage_path(source_path)
    safety_directory = _storage_path(safety_directory)
    if not source.is_file():
        raise migrations.MigrationError('备份文件不存在: %s' % source)
    current.parent.mkdir(parents=True, exist_ok=True)
    stage = current.parent / ('.scheduler-migrate-' + uuid4().hex + '.db')
    safety = None
    try:
        if current.is_file():
            safety_directory.mkdir(parents=True, exist_ok=True)
            name = 'scheduler_restore_backup_' + datetime.now().strftime('%Y-%m-%d_%H-%M-%S') + '_' + uuid4().hex[:8] + '.db'
            safety = safety_directory / name
            migrations.backup_database(current, safety)
        migration_source = safety if source == current else source
        report = migrations.migrate_copy(str(migration_source), str(stage))
        # A restore/activation is a new local calculation epoch even if its
        # preserved numeric revision matches an in-flight frozen publication.
        with closing(sqlite3.connect(str(stage))) as candidate:
            if candidate.execute('PRAGMA user_version').fetchone()[0]>=12:
                if current.is_file():
                    with closing(sqlite3.connect(str(current))) as live:
                        from backend.services.plan_recovery import preserve_on_restore
                        preserve_on_restore(live,candidate)
                candidate.execute('UPDATE query_revision SET epoch=? WHERE singleton=1',(str(uuid4()),));candidate.commit()
        _prepare_for_use(stage)
        from backend.services import scheduling
        _checkpoint_current()
        scheduling.invalidate_rest_days_cache()
        _replace_database(stage, current)
        return report, safety
    finally:
        migrations.remove_copy(stage)


def init_db():
    with activation_lock():return _init_db()


@serialized
def _init_db():
    """New databases and upgrades share the versioned migration implementation."""
    directory = _storage_path(DB_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    if os.path.isfile(DB_PATH):
        if migrations.is_current(DB_PATH):
            return {'schema_version':migrations.SCHEMA_VERSION,'migrations':[]}
        report, _ = _activate_copy(DB_PATH, directory / 'upgrade-backups')
        return report
    stage = directory / ('.scheduler-create-' + uuid4().hex + '.db')
    try:
        report = migrations.create_database(stage)
        _prepare_for_use(stage)
        _replace_database(stage, DB_PATH)
        return report
    finally:
        migrations.remove_copy(stage)


def get_config(key: str) -> Optional[str]:
    with get_db() as conn:
        row = conn.execute('SELECT value FROM config WHERE key=?', (key,)).fetchone()
        return row[0] if row else None


def set_config(key: str, value: str):
    with get_db() as conn:
        conn.execute('INSERT INTO config (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key,value))


@contextmanager
def read_db():
    """Short WAL read snapshot; local writes may continue.

    Restore still requires its exclusive checkpoint: an open read transaction
    makes that checkpoint refuse activation, rather than mixing database files.
    """
    path=_storage_path(DB_PATH)
    conn=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=5)
    conn.row_factory=sqlite3.Row
    try:yield conn
    finally:conn.close()


@contextmanager
def get_db():
    """A connection cannot survive a restore; reentrant use is permitted."""
    with DATABASE_LOCK:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
