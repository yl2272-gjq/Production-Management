"""小工具：哈希、时间字符串。"""

import hashlib
from datetime import datetime


def sha256_hex(text):
    """返回文本的 sha256 十六进制摘要。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_str():
    """本地时间字符串（秒级），用于 reported_at / login_at / sync_log.ts。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
