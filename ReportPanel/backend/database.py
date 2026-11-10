"""
SQLite 数据库初始化与连接管理（报工应用本地权威库）。

两张库：
- data/report.db         交检库：op_mapping / operation_reports / teams / app_settings / sync_log
- data/report_quality.db 检验库：qc_reports / sync_log
- data/scheduler_snapshot.db 排产库本地快照（从共享盘拉取的副本，只读）

两库均开 WAL；连接统一设置 busy_timeout（并发报工依赖 BEGIN IMMEDIATE + 等待）。
接口契约②锁定的对外列名必须原样存在，见 tests/test_database.py。
"""

import os
import json
import sqlite3
import uuid
import threading
from functools import wraps
from contextlib import contextmanager
from typing import Optional

from backend.utils import sha256_hex
from backend.runtime_config import get_config as get_runtime_config, require_isolated_path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RUNTIME = get_runtime_config() if 'CNC_CONFIG' in os.environ else None
DATA_DIR = _RUNTIME['data_dir'] if _RUNTIME else os.path.join(BASE_DIR, "data")
REPORT_DB_PATH = os.path.join(DATA_DIR, "report.db")
QC_DB_PATH = os.path.join(DATA_DIR, "report_quality.db")
SCHEDULER_SNAPSHOT_PATH = os.path.join(DATA_DIR, "scheduler_snapshot.db")

BUSY_TIMEOUT_MS = 5000
BUSINESS_LOCK = threading.RLock()
IDENTITY_LOCK = threading.RLock()
SNAPSHOT_LOCK = threading.RLock()  # pin/copy readers must finish before directory activation
DATA_EPOCH = uuid.uuid4().hex


def serialized(function):
    @wraps(function)
    def call(*args, **kwargs):
        with BUSINESS_LOCK, IDENTITY_LOCK:
            return function(*args, **kwargs)
    return call


def business_serialized(function):
    @wraps(function)
    def call(*args, **kwargs):
        with BUSINESS_LOCK:
            return function(*args, **kwargs)
    return call

# ── 建表脚本 ─────────────────────────────────────────

REPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS op_mapping (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    production_order_code TEXT NOT NULL,
    working_procedure_code TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'machining',
    task_id INTEGER,
    operation_id INTEGER,
    task_no TEXT,
    drawing_no TEXT,
    part_name TEXT,
    op_no TEXT,
    op_name TEXT,
    qty INTEGER,
    machine_no TEXT,
    start_time TEXT,
    end_time TEXT,
    match_level TEXT,
    warning TEXT,
    frozen INTEGER DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    UNIQUE(production_order_code, working_procedure_code)
);

CREATE TABLE IF NOT EXISTS operation_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mapping_id INTEGER NOT NULL,
    task_id INTEGER,
    op_no TEXT,
    team TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    reported_at TEXT NOT NULL,
    station TEXT,
    session_id TEXT,
    voided INTEGER DEFAULT 0,
    task_no TEXT,
    drawing_no TEXT,
    part_name TEXT,
    op_name TEXT
);

CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    pwd_hash TEXT NOT NULL,
    position INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT,
    ok INTEGER NOT NULL,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_reports_mapping ON operation_reports(mapping_id, voided);
CREATE INDEX IF NOT EXISTS idx_reports_team_ts ON operation_reports(team, reported_at);
CREATE INDEX IF NOT EXISTS idx_mapping_verified ON op_mapping(verified);
"""

QC_SCHEMA = """
CREATE TABLE IF NOT EXISTS qc_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mapping_id INTEGER NOT NULL,
    task_id INTEGER,
    op_no TEXT,
    team TEXT NOT NULL,
    qualified_qty INTEGER NOT NULL,
    rejected_qty INTEGER NOT NULL,
    reported_at TEXT NOT NULL,
    station TEXT,
    session_id TEXT,
    voided INTEGER DEFAULT 0,
    task_no TEXT,
    drawing_no TEXT,
    part_name TEXT,
    op_name TEXT
);

CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT,
    ok INTEGER NOT NULL,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_qc_reports_mapping ON qc_reports(mapping_id, voided);
CREATE INDEX IF NOT EXISTS idx_qc_reports_team_ts ON qc_reports(team, reported_at);
"""

# 首启默认设置（设计 §10 共享盘路径，部署时可改）
DEFAULT_SETTINGS = {
    "admin_pwd_hash": "",
    "path_scheduler_backup": r"\\TNAS-679F\public\排产数据备份",
    "path_mapping_file": r"\\TNAS-679F\public\报工映射",
    "path_report_output": r"\\TNAS-679F\public\交检数据",
    "path_qc_output": r"\\TNAS-679F\public\检验报工数据",
    "auto_pull_time": "08:00",
}
_PATH_SETTINGS = ('path_scheduler_backup', 'path_mapping_file',
                  'path_report_output', 'path_qc_output', 'task_publication_root', 'actual_publication_root')
if _RUNTIME:
    DEFAULT_SETTINGS.update({
        'path_scheduler_backup': os.path.join(_RUNTIME['share_root'], '计划', 'JJ', 'versions'),
        'path_mapping_file': os.path.join(_RUNTIME['share_root'], '生产任务', 'JJ', 'versions'),
        'path_report_output': os.path.join(_RUNTIME['backup_dir'], 'production'),
        'path_qc_output': os.path.join(_RUNTIME['backup_dir'], 'quality'),
    })

# 首启班组种子：一班/二班/三班/检验班，position 0-3，检验班固定 position==3
DEFAULT_TEAMS = [
    ("一班", sha256_hex("1111"), 0),
    ("二班", sha256_hex("1111"), 1),
    ("三班", sha256_hex("1111"), 2),
    ("检验班", sha256_hex("1111"), 3),
]


def db_path(key):
    """'report' → 交检库；'qc' → 检验库；'snapshot' → 排产副本。"""
    if key == "report":
        return REPORT_DB_PATH
    if key == "qc":
        return QC_DB_PATH
    if key == "snapshot":
        return SCHEDULER_SNAPSHOT_PATH
    raise ValueError("unknown db key: %s" % key)


@serialized
def _upgrade_coverage(conn):
    conn.executescript('''CREATE TABLE IF NOT EXISTS channel_coverage (
        unit_code TEXT NOT NULL, channel TEXT NOT NULL, card_op_id TEXT NOT NULL,
        evidence TEXT NOT NULL, covered_at TEXT NOT NULL,
        PRIMARY KEY(unit_code,channel,card_op_id));
        CREATE TABLE IF NOT EXISTS ChannelState (
        unit_code TEXT NOT NULL, channel TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        changed_at TEXT, PRIMARY KEY(unit_code,channel));''')
    if not conn.execute('SELECT 1 FROM schema_migrations WHERE version=7').fetchone():
        scopes=[s for row in conn.execute('SELECT scopes_json FROM accounts WHERE enabled=1') for s in json.loads(row[0])]
        for unit in ('JJ','HGX','PQ','CG','ZL'):
            for channel in (('direct',) if unit in ('CG','ZL') else ('production','quality')):
                enabled=int(any(s['unit_code']==unit and s['mode']==channel for s in scopes))
                conn.execute('INSERT OR IGNORE INTO ChannelState VALUES (?,?,?,NULL)',(unit,channel,enabled))
        conn.execute("INSERT INTO schema_migrations VALUES (7,'persistent_channel_coverage')")
    # No proof in an old mapping/account alone: legacy members remain unknown.


def init_db():
    """建目录、建表、开 WAL、种子数据（幂等，可重复调用）。"""
    from backend.services.restore import recover_pending_switch
    recover_pending_switch()
    os.makedirs(DATA_DIR, exist_ok=True)

    _backup_before_upgrade(REPORT_DB_PATH,'operation_reports')
    _backup_before_upgrade(QC_DB_PATH,'qc_reports')

    conn = sqlite3.connect(REPORT_DB_PATH)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(REPORT_SCHEMA)
        _seed_report(conn)
        _record_identity_columns(conn,'operation_reports')
        _upgrade_records(conn, 'operation_reports')
        _upgrade_publication(conn, True)
        _upgrade_mapping_namespace(conn)
        _upgrade_card_storage(conn)
        _upgrade_coverage(conn)
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(QC_DB_PATH)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(QC_SCHEMA)
        _record_identity_columns(conn,'qc_reports')
        _upgrade_records(conn, 'qc_reports')
        _upgrade_publication(conn, False)
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (5,'legacy_mapping_namespace')")
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (6,'once_per_card_storage')")
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (7,'persistent_channel_coverage')")
        _upgrade_first_article(conn)
        conn.commit()
    finally:
        conn.close()


def _upgrade_first_article(conn):
    """QC-only append-only events, independent of quantity reports and publication."""
    conn.execute('''CREATE TABLE IF NOT EXISTS first_article_checks (
        id INTEGER PRIMARY KEY, record_uid TEXT UNIQUE NOT NULL,
        card_op_id TEXT NOT NULL, unit_code TEXT NOT NULL,
        result TEXT NOT NULL CHECK(result IN ('pass','fail')),
        note TEXT NOT NULL DEFAULT '', account_id INTEGER NOT NULL,
        username TEXT NOT NULL, team_id TEXT NOT NULL, checked_at TEXT NOT NULL,
        voided INTEGER NOT NULL DEFAULT 0, void_reason TEXT,
        voided_by_account_id INTEGER, voided_by TEXT, voided_at TEXT,
        revision INTEGER NOT NULL DEFAULT 1)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_first_article_card_voided ON first_article_checks(card_op_id,voided)')
    conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (9,'first_article_checks')")


def _seed_report(conn):
    """班组种子（仅空表时）+ 默认设置（INSERT OR IGNORE）。"""
    _upgrade_access(conn)
    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)", (key, value)
        )


def _upgrade_access(conn):
    """Append-only local schema; old teams/mappings/reports stay historical."""
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, pwd_hash TEXT NOT NULL,
            personnel_unit TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT 'operator',
            enabled INTEGER NOT NULL DEFAULT 1, scopes_json TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS task_sources (
            unit_code TEXT PRIMARY KEY, status_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY, name TEXT NOT NULL);
        INSERT OR IGNORE INTO schema_migrations VALUES (2,'explicit_accounts_and_card_tasks');
    ''')
    account_cols = {r[1] for r in conn.execute('PRAGMA table_info(accounts)')}
    for name, definition in [('must_change_password', 'INTEGER NOT NULL DEFAULT 0'),
                             ('password_changed_at', 'TEXT')]:
        if name not in account_cols:
            conn.execute('ALTER TABLE accounts ADD COLUMN '+name+' '+definition)
    conn.execute('''CREATE TABLE IF NOT EXISTS account_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('password_reset','password_changed','account_created')),
        actor_account_id INTEGER, actor_username TEXT NOT NULL, at TEXT NOT NULL)''')
    conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (8,'account_password_lifecycle')")
    cols = {r[1] for r in conn.execute('PRAGMA table_info(op_mapping)')}
    for name, definition in [('source_kind', "TEXT NOT NULL DEFAULT 'legacy'"),
                             ('card_op_id', 'TEXT'), ('unit_code', 'TEXT'),
                             ('source_card_json', 'TEXT'), ('material_code','TEXT'),
                             ('quantity_text', 'TEXT'), ('active', 'INTEGER NOT NULL DEFAULT 1')]:
        if name not in cols:
            conn.execute('ALTER TABLE op_mapping ADD COLUMN '+name+' '+definition)
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_mapping_card_op ON op_mapping(card_op_id)')
    # Bootstrap uses an explicit local environment secret, never the old demo password.
    password = os.environ.get('CNC_BOOTSTRAP_ADMIN_PASSWORD')
    if password and not conn.execute("SELECT 1 FROM accounts WHERE role='admin'").fetchone():
        from backend.auth import hash_password
        conn.execute("INSERT INTO accounts(username,pwd_hash,role,scopes_json) VALUES (?,?, 'admin','[]')",
                     ('admin', hash_password(password)))


def _record_identity_columns(conn,table):
    columns={r[1] for r in conn.execute('PRAGMA table_info('+table+')')}
    for key,kind in [('account_id','INTEGER'),('card_op_id','TEXT'),('unit_code','TEXT'),('mode','TEXT'),('team_id','TEXT')]:
        if key not in columns:
            conn.execute('ALTER TABLE '+table+' ADD COLUMN '+key+' '+kind)


def _upgrade_mapping_namespace(conn):
    """Keep every old mapping/ID intact; formal keys have a separate namespace."""
    if conn.execute('SELECT 1 FROM schema_migrations WHERE version=5').fetchone():
        return
    import re
    conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='op_mapping'").fetchone()[0]
    indexes = [r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='op_mapping' AND sql IS NOT NULL")]
    sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='op_mapping'").fetchone()
    replacement, count = re.subn(r'UNIQUE\s*\(\s*production_order_code\s*,\s*working_procedure_code\s*\)',
        'UNIQUE(production_order_code, working_procedure_code, source_kind)', sql)
    if count != 1:
        raise ValueError('旧映射唯一键结构未知，迁移已停止')
    replacement = re.sub(r'^CREATE TABLE\s+(?:"op_mapping"|op_mapping)\s*',
        'CREATE TABLE op_mapping_v5 ', replacement, count=1)
    conn.execute(replacement)
    conn.execute('INSERT INTO op_mapping_v5 SELECT * FROM op_mapping')
    conn.execute('DROP TABLE op_mapping')
    conn.execute('ALTER TABLE op_mapping_v5 RENAME TO op_mapping')
    for statement in indexes:
        conn.execute(statement)
    if sequence:
        conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='op_mapping'", (sequence[0],))
    conn.execute('''CREATE TABLE mapping_quarantine (
        mapping_id INTEGER PRIMARY KEY, original_json TEXT NOT NULL,
        card_op_id TEXT NOT NULL, isolated_at TEXT NOT NULL, reason TEXT NOT NULL)''')
    conn.execute("INSERT INTO schema_migrations VALUES (5,'legacy_mapping_namespace')")


def _backup_before_upgrade(path,table):
    if not os.path.isfile(path): return
    # Online backup includes committed WAL contents; never overwrite the source or a checkpoint.
    source=sqlite3.connect('file:'+path.replace('\\','/')+'?mode=ro',uri=True)
    try:
        columns={r[1] for r in source.execute('PRAGMA table_info('+table+')')}
        migrated = source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='publication_outbox'").fetchone()
        version5 = source.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
        if version5: version5 = source.execute('SELECT 1 FROM schema_migrations WHERE version=5').fetchone()
        version6 = source.execute('SELECT 1 FROM schema_migrations WHERE version=6').fetchone() if version5 else None
        version7 = source.execute('SELECT 1 FROM schema_migrations WHERE version=7').fetchone() if version6 else None
        version9 = source.execute('SELECT 1 FROM schema_migrations WHERE version=9').fetchone() if version7 else None
        if migrated and 'revision' in columns and version5 and version6 and version7 and (table != 'qc_reports' or version9): return
        version = 'v9' if version7 and table == 'qc_reports' else ('v6' if version5 else ('v5' if migrated and 'revision' in columns else ('v4' if 'revision' in columns else ('v3' if 'account_id' in columns else 'v2'))))
        directory=os.path.join(DATA_DIR,'upgrade-backups')
        os.makedirs(directory,exist_ok=True)
        stem='report' if table=='operation_reports' else 'quality'
        target=os.path.join(directory,stem+'.before-'+version+'.'+uuid.uuid4().hex+'.db')
        with sqlite3.connect(target) as dest: source.backup(dest)
        verify_sqlite_file(target)
    finally:
        source.close()


def store_card(conn, raw):
    """Archive exact local text once; differing old evidence remains separately recoverable."""
    import json, hashlib
    card=json.loads(raw)
    card_id=hashlib.sha256(raw.encode('utf-8')).hexdigest()
    conn.execute('INSERT OR IGNORE INTO source_cards(card_id,sfc,body_json) VALUES (?,?,?)',
                 (card_id,card['sfc'],raw))
    return card_id


def _upgrade_card_storage(conn):
    if conn.execute('SELECT 1 FROM schema_migrations WHERE version=6').fetchone(): return
    import json
    conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.execute('CREATE TABLE IF NOT EXISTS source_cards (card_id TEXT PRIMARY KEY, sfc TEXT NOT NULL, body_json TEXT NOT NULL)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_source_cards_sfc ON source_cards(sfc)')
        cols={r[1] for r in conn.execute('PRAGMA table_info(op_mapping)')}
        if 'source_card_id' not in cols:
            conn.execute('ALTER TABLE op_mapping ADD COLUMN source_card_id TEXT REFERENCES source_cards(card_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_mapping_source_card ON op_mapping(source_card_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_mapping_unit_source ON op_mapping(unit_code,source_kind)')
        for raw, in conn.execute("SELECT DISTINCT source_card_json FROM op_mapping WHERE source_kind='card'").fetchall():
            if raw is None: raise ValueError('旧卡原文缺失，保留原库并核查')
            card=json.loads(raw)
            from backend.exchange_v1 import make_card_op_id
            route={op['card_op_id']:op for op in card['operations']}
            if len(route)!=len(card['operations']): raise ValueError('原卡路线工序身份重复，迁移停止')
            for row in conn.execute("SELECT card_op_id,production_order_code,working_procedure_code,unit_code FROM op_mapping WHERE source_kind='card' AND source_card_json=?",(raw,)):
                op=route.get(row[0])
                if (not op or row[1]!=card['sfc'] or row[2]!=op['procedure_code'] or row[3]!=op['unit_code']
                        or row[0]!=make_card_op_id(card['sfc'],op['seq'],op['procedure_code'])):
                    raise ValueError('旧卡身份/引用不一致，迁移停止')
            card_id=store_card(conn,raw)
            conn.execute("UPDATE op_mapping SET source_card_id=?,source_card_json=NULL WHERE source_kind='card' AND source_card_json=?",(card_id,raw))
        conn.execute("INSERT INTO schema_migrations VALUES (6,'once_per_card_storage')")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _upgrade_records(conn, table):
    """Each channel owns records, receipts and audit in its own write transaction."""
    conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    columns = {r[1] for r in conn.execute('PRAGMA table_info('+table+')')}
    additions = [('record_uid', 'TEXT'), ('revision', 'INTEGER NOT NULL DEFAULT 1')]
    if table == 'operation_reports':
        additions += [('qualified_qty', 'INTEGER NOT NULL DEFAULT 0'),
                      ('scrap_qty', 'INTEGER NOT NULL DEFAULT 0')]
    for name, kind in additions:
        if name not in columns:
            conn.execute('ALTER TABLE '+table+' ADD COLUMN '+name+' '+kind)
    for row in conn.execute('SELECT id FROM '+table+' WHERE record_uid IS NULL').fetchall():
        conn.execute('UPDATE '+table+' SET record_uid=? WHERE id=?', (str(uuid.uuid4()), row[0]))
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_'+table+'_uid ON '+table+'(record_uid)')
    if table == 'operation_reports' and 'qualified_qty' not in columns:
        conn.execute("UPDATE operation_reports SET qualified_qty=quantity WHERE mode='direct'")
    statements = '''
        CREATE TABLE IF NOT EXISTS request_receipts (
            request_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL, result_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS correction_audit (
            id INTEGER PRIMARY KEY, record_uid TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
            before_json TEXT NOT NULL, after_json TEXT NOT NULL, reason TEXT NOT NULL,
            account_id INTEGER NOT NULL, username TEXT NOT NULL, changed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL);
        INSERT OR IGNORE INTO schema_migrations VALUES (3,'idempotent_reports_and_corrections');
    '''
    for statement in statements.split(';'):
        if statement.strip():
            conn.execute(statement)


# ── 连接管理 ─────────────────────────────────────────

def _upgrade_publication(conn, report):
    conn.execute('''CREATE TABLE IF NOT EXISTS publication_outbox (
        unit_code TEXT PRIMARY KEY, requested INTEGER NOT NULL DEFAULT 0,
        published INTEGER NOT NULL DEFAULT 0)''')
    if report:
        conn.execute('CREATE TABLE IF NOT EXISTS publication_state (unit_code TEXT PRIMARY KEY, body_json TEXT NOT NULL)')
    if not conn.execute('SELECT 1 FROM schema_migrations WHERE version=4').fetchone():
        table = 'operation_reports' if report else 'qc_reports'
        for row in conn.execute('SELECT DISTINCT unit_code FROM '+table+' WHERE card_op_id IS NOT NULL').fetchall():
            mark_publication(conn, row[0])
        if report:
            for row in conn.execute('SELECT unit_code FROM task_sources').fetchall():
                mark_publication(conn, row[0])
    conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (4,'durable_publication_debt')")


def mark_publication(conn, unit):
    if unit not in ('JJ','HGX','PQ','CG','ZL'): raise ValueError('未知发布单位')
    conn.execute('''INSERT INTO publication_outbox(unit_code,requested,published) VALUES (?,1,0)
        ON CONFLICT(unit_code) DO UPDATE SET requested=requested+1''', (unit,))


@contextmanager
def get_conn(key):
    """
    原始连接（不自动提交）——BEGIN IMMEDIATE 事务由调用方控制。
    busy_timeout=5s：并发报工时后到的事务等待前事务提交后重读剩余。
    """
    BUSINESS_LOCK.acquire()
    conn = None
    try:
        conn = sqlite3.connect(db_path(key), timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
        yield conn
    finally:
        if conn is not None: conn.close()
        BUSINESS_LOCK.release()


@contextmanager
def get_db(key):
    """自动提交连接——简单读写用。"""
    with get_conn(key) as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


@contextmanager
def identity_conn():
    """WAL identity reads may run during a report transaction; restore waits for readers."""
    from pathlib import Path
    with IDENTITY_LOCK:
        conn=sqlite3.connect(Path(REPORT_DB_PATH).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
        conn.row_factory=sqlite3.Row
        try: yield conn
        finally: conn.close()


# ── 工具 ────────────────────────────────────────────

def verify_sqlite_file(path):
    """校验 SQLite 文件可打开且 quick_check 通过，否则抛异常。"""
    conn = sqlite3.connect(path)
    try:
        result = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    if result != "ok":
        raise sqlite3.DatabaseError("quick_check 失败: %s" % result)


# ── 设置读写 ─────────────────────────────────────────

def get_setting(key, default=None):
    """读设置值，不存在返回 default。"""
    with get_db("report") as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    value = row[0] if row else default
    if _RUNTIME and key in _PATH_SETTINGS and value:
        require_isolated_path(value, _RUNTIME)
    return value


def set_setting(key, value):
    """upsert 设置值。"""
    if _RUNTIME and key in _PATH_SETTINGS and value:
        require_isolated_path(value, _RUNTIME)
    with get_db("report") as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

