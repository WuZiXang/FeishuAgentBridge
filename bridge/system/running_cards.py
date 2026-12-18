"""还在执行的进度卡片。重启把进程杀掉之后，新进程靠这份清单改原卡片。

清单按飞书消息号记。卡片改成非进行中并且飞书已经写上之后才删。
已结束的卡片不在清单里，重启不会改它们。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from bridge.paths import bridge_temp_dir

DISCONNECT_TEXT = "app.py已被重启，当前执行断开"
_LOCK = threading.Lock()
_CLOSED: set[str] = set()
_HELD: dict[str, str] = {}


def state_dir() -> Path:
    return bridge_temp_dir()


def cards_path() -> Path:
    return state_dir() / "running_cards.json"


def flag_path() -> Path:
    return state_dir() / "restart_close_cards.flag"


def reset_memory() -> None:
    """测试清掉本进程里的已结束记录。磁盘清单另行删除。"""
    with _LOCK:
        _CLOSED.clear()
        _HELD.clear()


def remember_running_card(message_id: str, chat_id: str) -> None:
    """进度卡真正以卡片发出去之后记一笔。文字回退的消息号不要进来。"""
    message_id = (message_id or "").strip()
    chat_id = (chat_id or "").strip()
    if not message_id or not chat_id:
        return
    with _LOCK:
        if message_id in _CLOSED:
            return
        current = _read_or_empty()
        current[message_id] = chat_id
        _write(current)


def begin_terminal(message_id: str) -> None:
    """准备把这张卡改成非进行中。先从清单拿掉，避免改完之后进程被强杀仍留在清单里。"""
    message_id = (message_id or "").strip()
    if not message_id:
        return
    with _LOCK:
        current = _read_or_empty()
        chat_id = current.pop(message_id, "")
        if not chat_id:
            return
        _HELD[message_id] = chat_id
        _write(current)


def apply_terminal(message_id: str, outcome: str) -> None:
    """只有 running=False 的更新才调用。sent 记已结束；没写上飞书时，尚未成功过才放回。"""
    message_id = (message_id or "").strip()
    if not message_id:
        return
    with _LOCK:
        if outcome == "sent":
            _CLOSED.add(message_id)
            _HELD.pop(message_id, None)
            current = _read_or_empty()
            if message_id in current:
                current.pop(message_id, None)
                _write(current)
            return
        if message_id in _CLOSED:
            return
        chat_id = _HELD.get(message_id) or ""
        if not chat_id:
            return
        current = _read_or_empty()
        current[message_id] = chat_id
        _write(current)


def arm_close_cards() -> None:
    path = flag_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("1", encoding="utf-8")


def clear_close_cards() -> None:
    try:
        flag_path().unlink(missing_ok=True)
    except OSError:
        pass


def close_cards_requested() -> bool:
    return flag_path().is_file()


def load_running_cards() -> dict[str, str]:
    """文件不存在时抛 FileNotFoundError。内容坏了时抛异常，调用方留着重启标记。"""
    return _read_file()


def classify_restart_cards() -> tuple[str, dict[str, str]]:
    """absent / empty / unreadable / ready。这里不删标记。"""
    if not close_cards_requested():
        return "absent", {}
    try:
        cards = load_running_cards()
    except FileNotFoundError:
        return "empty", {}
    except Exception:
        return "unreadable", {}
    if not cards:
        return "empty", {}
    return "ready", dict(cards)


def _read_or_empty() -> dict[str, str]:
    try:
        return _read_file()
    except FileNotFoundError:
        return {}


def _read_file() -> dict[str, str]:
    path = cards_path()
    if not path.is_file():
        raise FileNotFoundError(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("running_cards.json 不是对象")
    result: dict[str, str] = {}
    for key, value in data.items():
        message_id = str(key or "").strip()
        chat_id = str(value or "").strip() if isinstance(value, str) else ""
        if message_id and chat_id:
            result[message_id] = chat_id
    return result


def _write(cards: dict[str, str]) -> None:
    path = cards_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(cards, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)
