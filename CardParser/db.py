# -*- coding: utf-8 -*-
"""排产库读取：tasks/operations 两表 -> dict 列表；备份目录定位最新 scheduler_*.db。"""
import os
import sqlite3


def load_scheduler(path):
    """读排产库（含 -wal 未合并数据）：返回 {"tasks": [...], "operations": [...]}。"""
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        tasks = [dict(r) for r in con.execute("SELECT * FROM tasks")]
        operations = [dict(r) for r in con.execute("SELECT * FROM operations")]
    finally:
        con.close()
    return {"tasks": tasks, "operations": operations}


def latest_backup(directory):
    """目录下最新一份 scheduler_*.db（忽略 -wal/-shm 伴随文件）；无则 None。"""
    best = None
    for name in os.listdir(directory):
        if name.startswith("scheduler_") and name.endswith(".db"):
            path = os.path.join(directory, name)
            if best is None or os.path.getmtime(path) > os.path.getmtime(best):
                best = path
    return best
