"""共享盘同步：sync_log 日志（拉取/热备份共用）；每日自动拉取（check_and_pull）。

自动拉取规则（设计裁决 10）：
- 后台守护线程每 ~30s 检查一次；
- 当前时间 >= auto_pull_time 且 last_pull_date != 今天 → 拉取（排产副本 + 映射导入）并记日期；
- 拉取失败不记日期（当日后续 tick 重试），失败详情写 sync_log(ok=0)，不影响报工。
"""



import backend.database as database
from backend.utils import now_str

CHECK_INTERVAL_SECONDS = 30

_thread = None


def add_sync_log(db_key, kind, target, ok, detail):
    """写同步日志（db_key: 'report' | 'qc'；kind: 'pull' | 'backup'）。"""
    with database.get_db(db_key) as conn:
        conn.execute(
            "INSERT INTO sync_log (ts, kind, target, ok, detail) VALUES (?, ?, ?, ?, ?)",
            (now_str(), kind, target, 1 if ok else 0, detail),
        )


def check_and_pull(now=None):
    """Compatibility callback: timed collection has been retired."""
    return None


def start_auto_pull():
    """Compatibility callback: no background consumer thread is created."""
    return None


def stop_auto_pull():
    return None
