"""
机加车间排产看板 — 报工数据管理（Task 3 新增模块，只做加法）

从共享盘拉取交检库（report_*.db）与检验库（report_quality_*.db）到本地只读副本，
并按接口契约②聚合汇总数据（交检数/合格数/已检数/流程卡任务判定）。

- 本模块为 Task 3 新增文件，不修改任何既有模块；既有排产库拉取/配置逻辑保持原样。
- 报工相关配置独立存放于 data/report_config.json，与既有 data/config.json 互不干扰。
- 拉取均为「临时文件 → 校验 → 原子替换」，校验失败保留旧数据。
- 读取列名严格按接口契约②：
    交检库 operation_reports(task_id, op_no, team, quantity, reported_at, voided)
            op_mapping(task_id, production_order_code, working_procedure_code, verified)
    检验库 qc_reports(task_id, op_no, team, qualified_qty, rejected_qty, reported_at, voided)
- 聚合：交检数=SUM(quantity)；合格数=SUM(qualified_qty)；已检=SUM(qualified_qty+rejected_qty)；
  均 WHERE task_id+op_no AND voided=0。无流程卡任务判定 = task_id 不在 op_mapping 中。
- task_id / op_no 两侧统一 CAST/str 归一化（sqlite 中 '3' 与 3 不等，JOIN/比较前显式转换）。

兼容 Python 3.8 / 3.14
"""

import glob
import json
import os
import shutil
import sqlite3
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from backend.database import get_db_path
from backend.runtime_config import get_config as get_runtime_config, require_isolated_path, ConfigError

# ── 路径推导 ──────────────────────────────────────────────
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)
# 报工数据目录，默认 <项目根>/data；测试/部署可用环境变量 DASHBOARD_DATA_DIR
# 覆盖（如 Web 冒烟测试指向临时目录，做到对真实数据零副作用）。
_RUNTIME = get_runtime_config()
DATA_DIR = (_RUNTIME['data_dir'] if _RUNTIME else
            os.environ.get("DASHBOARD_DATA_DIR") or os.path.join(PROJECT_ROOT, "data"))

REPORT_DB_NAME = "report.db"            # 交检库本地副本
QUALITY_DB_NAME = "report_quality.db"   # 检验库本地副本
REPORT_CONFIG_NAME = "report_config.json"

KIND_REPORT = "report"
KIND_QUALITY = "quality"

KIND_LABELS = {KIND_REPORT: "交检库", KIND_QUALITY: "检验库"}

# 接口契约②：读取列名锁死（校验只要求契约列存在，允许多余列）
_REQUIRED_TABLES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    KIND_REPORT: {
        "op_mapping": (
            "task_id", "production_order_code", "working_procedure_code", "verified",
        ),
        "operation_reports": (
            "task_id", "op_no", "team", "quantity", "reported_at", "voided",
        ),
    },
    KIND_QUALITY: {
        "qc_reports": (
            "task_id", "op_no", "team", "qualified_qty", "rejected_qty",
            "reported_at", "voided",
        ),
    },
}


# ══════════════════════════════════════════════════════════
# 报工配置读写（独立文件 data/report_config.json）
# ══════════════════════════════════════════════════════════

_DEFAULT_REPORT_CONFIG: Dict[str, str] = {
    "report_source": "",
    "qc_source": "",
    "report_last_pull_at": "",
    "report_last_pull_file": "",
    "quality_last_pull_at": "",
    "quality_last_pull_file": "",
}


def _report_config_path() -> str:
    return os.path.join(DATA_DIR, REPORT_CONFIG_NAME)


def _read_report_config(validate_paths=True) -> Dict[str, str]:
    """读取 data/report_config.json，返回 dict；文件不存在或无效时返回默认配置。"""
    path = _report_config_path()
    if not os.path.isfile(path):
        return dict(_DEFAULT_REPORT_CONFIG)

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, IOError):
        return dict(_DEFAULT_REPORT_CONFIG)

    config = dict(_DEFAULT_REPORT_CONFIG)
    if isinstance(data, dict):
        for key in _DEFAULT_REPORT_CONFIG:
            if key in data and isinstance(data[key], str):
                config[key] = data[key]
    if _RUNTIME and validate_paths:
        for key in ('report_source', 'qc_source'):
            if config[key]:
                require_isolated_path(config[key], _RUNTIME)
    return config


def get_report_config() -> Dict[str,str]:
    return _read_report_config()


def set_report_config(data: Dict[str, Any]) -> Dict[str, str]:
    """合并写入报工配置：只保留已知 key，忽略未知 key，返回完整配置。"""
    current = _read_report_config(validate_paths=False)
    for key in _DEFAULT_REPORT_CONFIG:
        if key in data and isinstance(data[key], str):
            current[key] = data[key]
    if _RUNTIME:
        for key in ('report_source', 'qc_source'):
            if current[key]:
                require_isolated_path(current[key], _RUNTIME)

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_report_config_path(), "w", encoding="utf-8") as f:
        json.dump(current, f, ensure_ascii=False, indent=2)

    return current


def get_report_db_path(kind: str) -> str:
    """返回交检库/检验库本地副本的绝对路径。"""
    name = REPORT_DB_NAME if kind == KIND_REPORT else QUALITY_DB_NAME
    return os.path.join(DATA_DIR, name)


# ══════════════════════════════════════════════════════════
# 报工库扫描与拉取
# ══════════════════════════════════════════════════════════

def scan_report_files(source_path: str, kind: str) -> List[Dict[str, Any]]:
    """扫描指定路径下的交检/检验库文件，按修改时间倒序排列。

    交检库匹配 report_*.db（显式排除 report_quality_*）；
    检验库匹配 report_quality_*.db。
    返回:
        [{"filename": str, "path": str, "size": int, "mtime": str}, ...]
    """
    if not source_path:
        return []
    require_isolated_path(source_path,_RUNTIME)

    if kind == KIND_REPORT:
        pattern = "report_*.db"
        exclude_prefix = "report_quality_"
    else:
        pattern = "report_quality_*.db"
        exclude_prefix = None

    result: List[Dict[str, Any]] = []
    try:
        for filepath in glob.glob(os.path.join(source_path, pattern)):
            name = os.path.basename(filepath)
            if exclude_prefix and name.startswith(exclude_prefix):
                continue
            try:
                require_isolated_path(filepath,_RUNTIME)
                stat = os.stat(filepath)
                result.append({
                    "filename": name,
                    "path": filepath,
                    "size": stat.st_size,
                    "mtime": datetime.fromtimestamp(stat.st_mtime).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    "mtime_ts": stat.st_mtime,
                })
            except (OSError,ConfigError):
                continue
    except Exception:
        return []

    # 按修改时间倒序（最新的在前），同时去重。
    # 同秒多份备份（如 report_xxx.db 与 report_xxx_2.db）秒级字符串无法区分先后，
    # 用时间戳浮点 + 文件名双键排序：_2 后缀为后写备份，内容更新，必须排在主名前。
    seen: Set[str] = set()
    unique: List[Dict[str, Any]] = []
    for item in sorted(
        result, key=lambda x: (x["mtime_ts"], x["filename"]), reverse=True
    ):
        if item["filename"] not in seen:
            seen.add(item["filename"])
            unique.append(item)

    return unique


def validate_report_db(path: str, kind: str) -> None:
    """校验文件是完整可用的 SQLite 数据库，且含契约②要求的表与列。

    校验失败时抛出 sqlite3.Error。
    """
    label = KIND_LABELS[kind]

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

        # 契约②要求的表与列必须存在（允许额外列，兼容真实报工库）
        for table, columns in _REQUIRED_TABLES[kind].items():
            rows = conn.execute("PRAGMA table_info({})".format(table)).fetchall()
            actual = {row[1] for row in rows}
            missing = [c for c in columns if c not in actual]
            if missing:
                raise sqlite3.Error(
                    "{}缺少契约列: 表 {} 缺 {}".format(
                        label, table, ", ".join(missing)
                    )
                )
    finally:
        conn.close()


def pull_report_latest(
    source_path: str,
    kind: str,
    dest: Optional[str] = None,
) -> Dict[str, Any]:
    """从数据源目录拉取最新交检/检验库到本地副本（原子拉取）。

    返回:
        {"ok": True,  "kind": str, "filename": str, "pulled_at": str, "size": int}
        {"ok": False, "error": str}
    校验失败保留旧数据（临时文件在替换前校验）。
    """
    label = KIND_LABELS[kind]
    if not source_path:
        return {"ok": False, "error": "未配置{}源路径".format(label)}

    try:
        files = scan_report_files(source_path, kind)
    except Exception as e:
        return {"ok": False, "error": "访问{}路径失败: {}".format(label, e)}

    if not files:
        pattern = "report_*.db" if kind == KIND_REPORT else "report_quality_*.db"
        return {
            "ok": False,
            "error": "{}源路径下未找到 .db 文件 ({}):\n{}".format(label, pattern, source_path),
        }

    latest = files[0]
    dest = dest or get_report_db_path(kind)
    tmp = dest + ".tmp"

    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(latest["path"], tmp)
    except OSError as e:
        return {"ok": False, "error": "复制文件失败: {}".format(e)}

    try:
        validate_report_db(tmp, kind)
    except sqlite3.Error as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "{}文件校验失败，已放弃拉取: {}".format(label, e)}

    try:
        os.replace(tmp, dest)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "替换本地{}失败: {}".format(label, e)}

    pulled_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    set_report_config({
        kind + "_last_pull_at": pulled_at,
        kind + "_last_pull_file": latest["filename"],
    })

    return {
        "ok": True,
        "kind": kind,
        "filename": latest["filename"],
        "pulled_at": pulled_at,
        "size": latest["size"],
    }


# ══════════════════════════════════════════════════════════
# 汇总聚合（接口契约②）
# ══════════════════════════════════════════════════════════

def _norm_key(value: Any) -> str:
    """把 task_id / op_no 统一为字符串键。

    sqlite 中 '3'（TEXT）与 3（INTEGER）不等，聚合与匹配前显式归一化。
    """
    return str(value).strip()


def _open_ro(path: str) -> sqlite3.Connection:
    """以只读模式打开 sqlite 文件。"""
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _aggregate_report_rows(
    conn: sqlite3.Connection,
    table: str,
    exprs: List[Tuple[str, str]],
) -> Dict[str, int]:
    """聚合报工记录表。

    exprs: [(结果键, SQL 求和表达式), ...]
    返回: {"task_id:op_no": 求和值, ...}（键两侧均已归一化，WHERE voided=0）
    """
    cols = ", ".join(
        "SUM({}) AS {}".format(expr, key) for key, expr in exprs
    )
    sql = (
        "SELECT CAST(task_id AS TEXT) AS tid, CAST(op_no AS TEXT) AS op, {}"
        " FROM {}"
        " WHERE voided = 0 AND task_id IS NOT NULL AND op_no IS NOT NULL"
        " GROUP BY CAST(task_id AS TEXT), CAST(op_no AS TEXT)"
    ).format(cols, table)

    result: Dict[str, int] = {}
    for row in conn.execute(sql).fetchall():
        key = _norm_key(row["tid"]) + ":" + _norm_key(row["op"])
        for out_key, _ in exprs:
            value = row[out_key] or 0
            result[key] = result.get(key, 0) + int(value)
    return result


def _read_op_mapping(conn: sqlite3.Connection) -> Tuple[Set[str], Set[str], bool]:
    """读取 op_mapping：返回 (有卡任务 id 集合, 有卡工序键集合, 是否含 op_no 列)。

    无流程卡任务判定 = task_id 不在 op_mapping 中（任意行即视为有卡，不看 verified）。
    契约②只锁死 task_id/production_order_code/working_procedure_code/verified 四列；
    op_no 列为增强显示的可选列（真实报工库有）：存在时按 (task_id, op_no) 判定工序映射，
    否则工序映射退化为任务级判定（有卡任务的工序均视为有映射）。
    """
    table_cols = {row[1] for row in conn.execute("PRAGMA table_info(op_mapping)").fetchall()}
    has_op_no = "op_no" in table_cols

    if has_op_no:
        rows = conn.execute(
            "SELECT task_id, op_no FROM op_mapping"
            " WHERE task_id IS NOT NULL AND op_no IS NOT NULL"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT task_id FROM op_mapping WHERE task_id IS NOT NULL"
        ).fetchall()

    task_ids: Set[str] = set()
    op_keys: Set[str] = set()
    for row in rows:
        tid = _norm_key(row["task_id"])
        task_ids.add(tid)
        if has_op_no:
            op_keys.add(tid + ":" + _norm_key(row["op_no"]))
    return task_ids, op_keys, has_op_no


def build_summary(
    scheduler_path: Optional[str] = None,
    report_path: Optional[str] = None,
    quality_path: Optional[str] = None,
) -> Dict[str, Any]:
    """汇总排产库 + 交检库 + 检验库的看板报工数据。

    返回:
    {
      "report":  {"pulled": bool, "last_pull_at": str, "last_pull_file": str, "source_path": str},
      "quality": {"pulled": bool, ...},
      "tasks": {
        "<task_id>": {
          "has_card": bool,            # task_id 是否在交检库 op_mapping 中
          "total_ops": int,            # 排产库该任务工序总数
          "finished_ops": int,         # 完工工序数（完工 = 合格数 ≥ 工序数量）
          "ops": {
            "<op_no>": {
              "qty": int|null,         # 工序数量（排产库 operation 的数量）
              "submitted": int,        # 交检数
              "qualified": int,        # 合格数
              "inspected": int,        # 已检（合格+不合格）
              "mapped": bool           # 该工序是否在 op_mapping 中
            }
          }
        }
      }
    }
    路径参数仅供测试注入；默认使用 data/ 下的本地库。
    """
    if scheduler_path is None and report_path is None and quality_path is None:
        from backend.source_cache import default_cache
        return default_cache().summary()
    sched_path = scheduler_path or get_db_path()
    rep_path = report_path or get_report_db_path(KIND_REPORT)
    qual_path = quality_path or get_report_db_path(KIND_QUALITY)

    rcfg = get_report_config()
    errors = {}

    def _info(kind: str, pulled: bool) -> Dict[str, Any]:
        return {
            "pulled": pulled,
            "state": "refresh_failed" if kind in errors else "ok" if pulled else "never_connected",
            "error": errors.get(kind),
            "last_pull_at": rcfg.get(kind + "_last_pull_at", ""),
            "last_pull_file": rcfg.get(kind + "_last_pull_file", ""),
            "source_path": rcfg.get(
                "report_source" if kind == KIND_REPORT else "qc_source", ""
            ),
        }

    report_pulled = os.path.isfile(rep_path)
    quality_pulled = os.path.isfile(qual_path)

    # ── 交检库：流程卡判定 + 交检数 ──
    card_task_ids: Set[str] = set()
    card_op_keys: Set[str] = set()
    mapping_has_op_no = False
    submitted: Dict[str, int] = {}
    if report_pulled:
        try:
            conn = _open_ro(rep_path)
            try:
                card_task_ids, card_op_keys, mapping_has_op_no = _read_op_mapping(conn)
                submitted = _aggregate_report_rows(
                    conn, "operation_reports", [("sum_qty", "quantity")]
                )
            finally:
                conn.close()
        except sqlite3.Error as exc:
            errors[KIND_REPORT] = str(exc)
            report_pulled = False

    # ── 检验库：合格数 + 已检数 ──
    qualified: Dict[str, int] = {}
    inspected: Dict[str, int] = {}
    if quality_pulled:
        try:
            conn = _open_ro(qual_path)
            try:
                qualified = _aggregate_report_rows(
                    conn, "qc_reports", [("sum_qual", "qualified_qty")]
                )
                inspected = _aggregate_report_rows(
                    conn, "qc_reports", [("sum_insp", "qualified_qty + rejected_qty")]
                )
            finally:
                conn.close()
        except sqlite3.Error as exc:
            errors[KIND_QUALITY] = str(exc)
            quality_pulled = False

    # ── 排产库工序 → 任务/工序汇总 ──
    tasks: Dict[str, Dict[str, Any]] = {}
    if os.path.isfile(sched_path):
        try:
            conn = _open_ro(sched_path)
            try:
                rows = conn.execute(
                    "SELECT task_id, op_no, quantity FROM operations"
                    " ORDER BY task_id, op_no"
                ).fetchall()
            finally:
                conn.close()

            for row in rows:
                tid = _norm_key(row["task_id"])
                op_no = _norm_key(row["op_no"])
                key = tid + ":" + op_no
                qty = row["quantity"]

                task = tasks.setdefault(tid, {
                    "has_card": tid in card_task_ids,
                    "total_ops": 0,
                    "finished_ops": 0,
                    "ops": {},
                })
                task["total_ops"] += 1
                if mapping_has_op_no:
                    op_mapped = key in card_op_keys
                else:
                    # op_mapping 无 op_no 列：工序级映射退化为任务级判定
                    op_mapped = tid in card_task_ids
                task["ops"][op_no] = {
                    "qty": qty,
                    "submitted": submitted.get(key, 0) if report_pulled else None,
                    "qualified": qualified.get(key, 0) if quality_pulled else None,
                    "inspected": inspected.get(key, 0) if quality_pulled else None,
                    "mapped": op_mapped,
                }
                # 完工判定 = 该工序合格数 ≥ 工序数量
                if quality_pulled and qty is not None and qualified.get(key, 0) >= qty:
                    task["finished_ops"] += 1
        except sqlite3.Error as exc:
            errors['scheduler'] = str(exc)
            tasks = {}

    return {
        "report": _info(KIND_REPORT, report_pulled),
        "quality": _info(KIND_QUALITY, quality_pulled),
        "tasks": tasks,
        "errors": errors,
    }

