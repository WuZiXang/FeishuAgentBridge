"""同一个目录的飞书桥只能开一份。

两份同时开着时，各自收飞书事件、各自去重，同一条消息会被回复两次；
后开的那份启动时还会按进程记录结束前一份的 Cursor bridge。
锁是系统对打开着的文件加的，进程不管怎么退出都会放开，不会留下要手工清的残留。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import IO

from bridge.paths import BRIDGE_STATE_DIR

LOCK_FILE = BRIDGE_STATE_DIR / "bridge.lock"
# 锁加在文件很靠后的一个字节上，开头写的进程号别的进程照样能读。
_LOCK_OFFSET = 1 << 30

_held: dict[str, IO[bytes]] = {}


def acquire(path: Path | None = None) -> bool:
    """占住这个目录的运行锁。已经被另一份占着时返回 False。"""
    target = Path(path) if path is not None else LOCK_FILE
    key = str(target)
    if key in _held:
        return True
    if os.name != "nt":
        return True
    import msvcrt

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle = open(target, "a+b")
    except OSError:
        return False
    try:
        handle.seek(_LOCK_OFFSET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return False
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()).encode("ascii"))
        handle.flush()
    except OSError:
        pass
    _held[key] = handle
    return True


def release(path: Path | None = None) -> None:
    """放开运行锁。正常退出不用调，进程结束时系统会放开。"""
    target = Path(path) if path is not None else LOCK_FILE
    handle = _held.pop(str(target), None)
    if handle is not None:
        handle.close()


def holder_pid(path: Path | None = None) -> int:
    """占着锁的那一份的进程号。读不出来返回 0。"""
    target = Path(path) if path is not None else LOCK_FILE
    try:
        raw = target.read_bytes()[:16].decode("ascii", "ignore").strip()
    except OSError:
        return 0
    return int(raw) if raw.isdigit() else 0
