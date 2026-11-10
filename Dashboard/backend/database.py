"""
机加车间排产看板 — 数据库管理
只读访问排产工具的 scheduler.db，管理备份拉取和配置读写。

兼容 Python 3.8 / 3.14
"""

import glob
import json
import os
import shutil
import re
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional

import sqlite3
from backend.runtime_config import get_config as get_runtime_config, require_isolated_path, ConfigError

# ── 路径推导 ──────────────────────────────────────────────
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)
_RUNTIME = get_runtime_config()
DATA_DIR = _RUNTIME['data_dir'] if _RUNTIME else os.path.join(PROJECT_ROOT, "data")
DB_NAME = "scheduler.db"
CONFIG_NAME = "config.json"


# ══════════════════════════════════════════════════════════
# 数据库路径
# ══════════════════════════════════════════════════════════

def get_db_path() -> str:
    """返回 data/scheduler.db 的绝对路径"""
    return os.path.join(DATA_DIR, DB_NAME)


# ══════════════════════════════════════════════════════════
# 只读数据库连接
# ══════════════════════════════════════════════════════════

@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    """以只读模式打开 scheduler.db 的上下文管理器

    用法:
        with get_db() as conn:
            rows = conn.execute("SELECT ...").fetchall()

    异常:
        FileNotFoundError — 数据库文件不存在
        sqlite3.Error     — 数据库无法打开或已损坏
    """
    db_path = get_db_path()
    if not os.path.isfile(db_path):
        raise FileNotFoundError(
            f"数据库文件不存在: {db_path}\n请先在设置面板中配置备份源路径并拉取最新数据。"
        )

    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        yield conn
    except sqlite3.Error as e:
        raise sqlite3.Error("无法以只读模式打开数据库: {}".format(e))
    finally:
        if conn is not None:
            conn.close()


# ══════════════════════════════════════════════════════════
# 配置读写
# ══════════════════════════════════════════════════════════

def _config_path() -> str:
    return os.path.join(DATA_DIR, CONFIG_NAME)


_DEFAULT_CONFIG: Dict[str, str] = {
    "backup_source": "",
    "card_source": "",
    "plan_source": "",
    "actual_source": "",
    "auto_pull_time": "08:00",
    "last_pull_at": "",
    "last_pull_file": "",
}


def _read_config(validate_paths=True) -> Dict[str, str]:
    """读取 data/config.json，返回 dict。

    如果文件不存在或内容无效，返回默认配置。
    """
    path = _config_path()
    if not os.path.isfile(path):
        return dict(_DEFAULT_CONFIG)

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, IOError):
        return dict(_DEFAULT_CONFIG)

    # 合并：确保所有默认 key 都存在
    config = dict(_DEFAULT_CONFIG)
    if isinstance(data, dict):
        for key in _DEFAULT_CONFIG:
            if key in data and isinstance(data[key], str):
                config[key] = data[key]
    if _RUNTIME and validate_paths:
        for key in ('backup_source', 'card_source', 'plan_source', 'actual_source'):
            if config[key]: require_isolated_path(config[key], _RUNTIME)
    return config


def get_config() -> Dict[str,str]:
    return _read_config()


def set_config(data: Dict[str, Any]) -> Dict[str, str]:
    """合并写入配置：读取现有配置，用传入的 data 覆盖，写回文件。

    只保留已知 key，忽略未知 key。
    返回写入后的完整配置。
    """
    # Validate the merged replacement, so a formerly allowed persisted path
    # can be repaired locally without first reading from that old source.
    current = _read_config(validate_paths=False)
    for key in _DEFAULT_CONFIG:
        if key in data and isinstance(data[key], str):
            current[key] = data[key]
    if _RUNTIME:
        for key in ('backup_source', 'card_source', 'plan_source', 'actual_source'):
            if current[key]: require_isolated_path(current[key], _RUNTIME)

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_config_path() + ".tmp", "w", encoding="utf-8") as f:
        json.dump(current, f, ensure_ascii=False, indent=2)

    os.replace(_config_path() + ".tmp", _config_path())
    return current


# ══════════════════════════════════════════════════════════
# 备份扫描与拉取
# ══════════════════════════════════════════════════════════

def scan_backups(source_path: str) -> List[Dict[str, Any]]:
    """扫描常规时间命名的 backup/scheduler 备份，排除恢复安全包等文件，
    按修改时间倒序排列。

    返回:
        [{"filename": str, "path": str, "size": int, "mtime": str}, ...]
    """
    if not source_path:
        return []
    require_isolated_path(source_path,_RUNTIME)

    result: List[Dict[str, Any]] = []
    patterns = ["scheduler_*.db", "backup_*.db"]

    for pattern in patterns:
        full_pattern = os.path.join(source_path, pattern)
        try:
            for filepath in glob.glob(full_pattern):
                try:
                    if not re.fullmatch(r'(?:scheduler|backup)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_[0-9a-f]{8}|_\d+)?\.db',os.path.basename(filepath)):
                        continue
                    if not os.path.isfile(filepath): continue
                    require_isolated_path(filepath,_RUNTIME)
                    stat = os.stat(filepath)
                    result.append({
                        "filename": os.path.basename(filepath),
                        "path": filepath,
                        "size": stat.st_size,
                        "mtime": datetime.fromtimestamp(stat.st_mtime).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    })
                except (OSError,ConfigError):
                    continue
        except Exception:
            continue

    # 按修改时间倒序（最新的在前），同时去重
    seen: set = set()
    unique: List[Dict[str, Any]] = []
    for item in sorted(result, key=lambda x: x["mtime"], reverse=True):
        if item["filename"] not in seen:
            seen.add(item["filename"])
            unique.append(item)

    return unique


def _validate_sqlite_file(path: str) -> None:
    """校验文件是完整可用的 SQLite 数据库，校验失败时抛出 sqlite3.Error。"""
    try:
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                raise sqlite3.Error("文件头不是 SQLite 数据库")
    except OSError as e:
        raise sqlite3.Error("无法读取文件: {}".format(e))

    conn = sqlite3.connect(path)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()
        if result is None or result[0] != "ok":
            raise sqlite3.Error("数据库完整性检查未通过")
    finally:
        conn.close()


def pull_latest(source_path: str) -> Dict[str, Any]:
    """从备份目录拉取最新 .db 文件到 data/scheduler.db

    返回:
        {"ok": True,  "filename": str, "pulled_at": str, "size": int}
        {"ok": False, "error": str}
    """
    if not source_path:
        return {"ok": False, "error": "未配置备份源路径"}
    if _RUNTIME:
        require_isolated_path(source_path, _RUNTIME)

    # 先尝试扫描，扫描失败带明确错误信息
    try:
        backups = scan_backups(source_path)
    except Exception as e:
        return {"ok": False, "error": "访问备份路径失败: {}".format(e)}

    if not backups:
        return {
            "ok": False,
            "error": "备份源路径下未找到合规常规备份（不使用恢复安全包或猜测其他文件）:\n{}".format(source_path),
        }

    latest = backups[0]
    dest = get_db_path()
    tmp = dest + ".tmp"

    # 原子拉取：先复制到临时文件并校验，成功后再替换正式文件，
    # 避免网络中断或半写文件把本地数据库覆盖成损坏文件。
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        shutil.copy2(latest["path"], tmp)
    except OSError as e:
        return {"ok": False, "error": "复制文件失败: {}".format(e)}

    try:
        _validate_sqlite_file(tmp)
    except sqlite3.Error as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "备份文件校验失败，已放弃拉取: {}".format(e)}

    try:
        os.replace(tmp, dest)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "替换本地数据库失败: {}".format(e)}

    pulled_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    set_config({
        "last_pull_at": pulled_at,
        "last_pull_file": latest["filename"],
    })

    return {
        "ok": True,
        "filename": latest["filename"],
        "pulled_at": pulled_at,
        "size": latest["size"],
    }

