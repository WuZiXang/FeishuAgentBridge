"""窗口日志落盘。窗口里只留最近 1000 行，卡片回执这类要事后复查的记录靠这份文件。"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path

from bridge.paths import BRIDGE_LOG_FILE

# 超过这个大小就把当前文件改名成 .1，只保留一份旧的。
LOG_MAX_BYTES = 5 * 1024 * 1024

_lock = threading.Lock()
_STAMPED_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ")


def log_file_path() -> Path:
    custom = os.environ.get("FEISHU_BRIDGE_LOG", "").strip()
    return Path(custom) if custom else BRIDGE_LOG_FILE


def write_log_line(text: str) -> None:
    """写一行。已经带时间的行不再加时间。写不进去不影响主流程。"""
    line = str(text).rstrip()
    if not line:
        return
    if not _STAMPED_RE.match(line):
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + line
    path = log_file_path()
    with _lock:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if path.stat().st_size >= LOG_MAX_BYTES:
                    os.replace(path, path.with_name(path.name + ".1"))
            except FileNotFoundError:
                pass
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass
