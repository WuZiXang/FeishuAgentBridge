"""飞书 @ 的名字给模型看，open_id 只留在本地库里。"""

from __future__ import annotations

import contextvars
import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from bridge.feishu.intake import _is_all_mention, _mention_open_id

_LOCK = threading.Lock()
_BOT: contextvars.ContextVar[str] = contextvars.ContextVar("feishu_mention_bot", default="")
# _KNOWN_BOTS 只放这个机器人自己的 open_id。自家 app_id 放 _KNOWN_APP_IDS。群里别的机器人放 _OTHER_BOTS。
_KNOWN_BOTS: set[str] = set()
_KNOWN_APP_IDS: set[str] = set()
_OTHER_BOTS: set[str] = set()
PEOPLE_PREFIX = "本条 @ 到的人："
BOTS_PREFIX = "本条 @ 到的其他机器人："
_LIBRARY: Path | None = None
class _LibraryUnreadable(Exception):
    pass


def library_path() -> Path:
    if _LIBRARY is not None:
        return _LIBRARY
    return Path(__file__).resolve().parents[2] / "data" / "state" / "mention_users.json"


def set_library_path(path: Path | None) -> None:
    global _LIBRARY
    _LIBRARY = path


def note_bot_app_id(value: str) -> None:
    """记下这个应用自己的 app_id。获取消息时 @ 自己回来的是 cli_，不是 open_id。"""
    app_id = (value or "").strip()
    if not app_id.startswith("cli_"):
        return
    with _LOCK:
        _KNOWN_APP_IDS.add(app_id)
        _OTHER_BOTS.discard(app_id)


def note_bot_open_id(value: str) -> None:
    """记下机器人自己的 open_id。之后即使当前会话还没带上它，也不入库。"""
    open_id = (value or "").strip()
    if not open_id.startswith("ou_"):
        return
    with _LOCK:
        _KNOWN_BOTS.add(open_id)
        path = library_path()
        try:
            current = _load(path)
        except _LibraryUnreadable:
            return
        if open_id not in current:
            return
        del current[open_id]
        _write(path, current)


def note_other_bot(value: str) -> None:
    """记下群里别的机器人。它不进人名库，回复时也就 @ 不到它。"""
    open_id = (value or "").strip()
    if not open_id:
        return
    with _LOCK:
        if open_id in _KNOWN_BOTS or open_id in _KNOWN_APP_IDS or open_id in _OTHER_BOTS:
            return
        _OTHER_BOTS.add(open_id)
        if not open_id.startswith("ou_"):
            return
        path = library_path()
        try:
            current = _load(path)
        except _LibraryUnreadable:
            return
        if open_id in current:
            del current[open_id]
            _write(path, current)


def is_bot_id(value: str) -> bool:
    """这个 id 是不是机器人，自己和别的机器人都算。"""
    open_id = (value or "").strip()
    if not open_id:
        return False
    if open_id.startswith("cli_"):
        return True
    with _LOCK:
        return open_id in _KNOWN_BOTS or open_id in _OTHER_BOTS


def set_bot_open_id(value: str) -> str:
    previous = _BOT.get()
    open_id = (value or "").strip()
    _BOT.set(open_id)
    note_bot_open_id(open_id)
    return previous


def restore_bot_open_id(value: str) -> None:
    _BOT.set(value or "")


def current_bot() -> str:
    return _BOT.get()


@dataclass(frozen=True)
class MentionEntry:
    key: str
    name: str
    open_id: str
    is_all: bool
    is_bot: bool = False


def mention_entries(message: Any, *, included_ids: list[str] | None = None) -> list[MentionEntry]:
    found: list[MentionEntry] = []
    seen: set[tuple[str, str, str]] = set()
    for item in getattr(message, "mentions", None) or []:
        key = str(getattr(item, "key", "") or "").strip()
        name = str(getattr(item, "name", "") or "").strip()
        open_id = _mention_open_id(item)
        is_all = _is_all_mention(item) or key in {"@_all", "@all"}
        if included_ids is not None and ("all" if is_all else open_id) not in included_ids:
            continue
        kind = str(getattr(item, "mentioned_type", "") or "").strip().lower()
        marker = (key, name, open_id)
        if marker in seen:
            continue
        seen.add(marker)
        found.append(
            MentionEntry(key=key, name=name, open_id=open_id, is_all=is_all, is_bot=kind in {"bot", "app"})
        )
    return found


def is_self_id(value: str, bot_open_id: str = "") -> bool:
    """这个 id 是不是这个机器人自己。自己的 open_id 和 app_id 都算。"""
    ident = (value or "").strip()
    if not ident:
        return False
    with _LOCK:
        if ident in _KNOWN_BOTS or ident in _KNOWN_APP_IDS:
            return True
    return bool((bot_open_id or "").strip()) and ident == (bot_open_id or "").strip()


def _is_self(entry: MentionEntry, bot_open_id: str) -> bool:
    """@ 的是这个机器人自己。"""
    return is_self_id(entry.open_id, bot_open_id)


def _is_other_bot(entry: MentionEntry, bot_open_id: str) -> bool:
    """@ 的是群里别的机器人。名字照常给模型看，但不进人名库。"""
    if entry.is_all or _is_self(entry, bot_open_id):
        return False
    open_id = (entry.open_id or "").strip()
    if entry.is_bot or open_id.startswith("cli_"):
        return True
    with _LOCK:
        return bool(open_id) and open_id in _OTHER_BOTS


def _key_number(key: str) -> int:
    matched = re.search(r"(\d+)$", key or "")
    return int(matched.group(1)) if matched else -1


def apply_mention_keys(text: str, entries: list[MentionEntry], bot_open_id: str = "") -> str:
    """把 @_user_N 换成 @名字，别的机器人也换。@ 这个机器人自己的不换。长编号先换，避免 @_user_1 改坏 @_user_10。"""
    result = text or ""
    ordered = sorted(entries, key=lambda item: _key_number(item.key), reverse=True)
    for entry in ordered:
        if not entry.key or _is_self(entry, bot_open_id):
            continue
        if entry.is_all:
            replacement = "@所有人"
        elif entry.name:
            replacement = f"@{entry.name}"
        else:
            replacement = "@未命名"
        pattern = re.compile(re.escape(entry.key) + r"(?!\d)")
        result = pattern.sub(replacement, result)
    return result


def apply_self_as_you(text: str, entries: list[MentionEntry], bot_open_id: str = "") -> str:
    """引用、历史和当前这句都把自己写成「@你」。不要写进 apply_mention_keys。长编号先换，避免 @_user_1 改坏 @_user_10。"""
    result = text or ""
    ordered = sorted(entries, key=lambda item: _key_number(item.key), reverse=True)
    for entry in ordered:
        if not entry.key or not _is_self(entry, bot_open_id):
            continue
        pattern = re.compile(re.escape(entry.key) + r"(?!\d)")
        result = pattern.sub("@你", result)
    return result


def text_for_model(text: str, entries: list[MentionEntry], bot_open_id: str = "") -> str:
    """当前这句和话题旁白交给模型：别人换成 @名字，自己写成「@你」，句首的「@你」留下来。"""
    from bridge.feishu.rules import normalize_user_text

    shown = apply_self_as_you(apply_mention_keys(text, entries, bot_open_id), entries, bot_open_id)
    keep = set(kept_names(entries, bot_open_id))
    if any(entry.key and _is_self(entry, bot_open_id) for entry in entries):
        keep.add("你")
    return normalize_user_text(shown, keep)


def kept_names(entries: list[MentionEntry], bot_open_id: str = "") -> set[str]:
    names: set[str] = set()
    for entry in entries:
        if entry.is_all or _is_self(entry, bot_open_id):
            continue
        if entry.name:
            names.add(entry.name)
        else:
            names.add("未命名")
    return names


def other_bot_names(entries: list[MentionEntry], bot_open_id: str = "") -> list[str]:
    names: list[str] = []
    for entry in entries:
        if not _is_other_bot(entry, bot_open_id):
            continue
        label = entry.name or "未命名"
        if label not in names:
            names.append(label)
    return names


def names_line(entries: list[MentionEntry], bot_open_id: str = "") -> str:
    """只给模型看名字，不给 open_id。人和别的机器人分开写，这个机器人自己不写。"""
    people: list[str] = []
    for entry in entries:
        if entry.is_all or _is_self(entry, bot_open_id) or _is_other_bot(entry, bot_open_id):
            continue
        label = entry.name or "未命名"
        if label not in people:
            people.append(label)
    bots = other_bot_names(entries, bot_open_id)
    parts: list[str] = []
    if people:
        parts.append(PEOPLE_PREFIX + "、".join(people))
    if bots:
        parts.append(BOTS_PREFIX + "、".join(bots))
    return "；".join(parts)


def _storable(entries: list[MentionEntry], bot_open_id: str) -> list[MentionEntry]:
    chosen: dict[str, MentionEntry] = {}
    for entry in entries:
        open_id = (entry.open_id or "").strip()
        if entry.is_all or not open_id.startswith("ou_"):
            continue
        if _is_self(entry, bot_open_id) or _is_other_bot(entry, bot_open_id):
            continue
        previous = chosen.get(open_id)
        if previous is None or (not previous.name and entry.name):
            chosen[open_id] = entry
    return list(chosen.values())


def _now_iso() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def _load(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _LibraryUnreadable from exc
    if not isinstance(payload, dict):
        raise _LibraryUnreadable
    clean: dict[str, dict[str, str]] = {}
    for key, value in payload.items():
        open_id = str(key or "").strip()
        if not open_id.startswith("ou_") or not isinstance(value, dict):
            continue
        clean[open_id] = {
            "name": str(value.get("name") or ""),
            "updated_at": str(value.get("updated_at") or ""),
        }
    return clean


def known_display_names() -> dict[str, str]:
    with _LOCK:
        try:
            people = _load(library_path())
        except _LibraryUnreadable:
            return {}
    return {peer: item["name"] for peer, item in people.items() if item["name"] not in {"", "未命名", peer}}


def remember_mentions(entries: list[MentionEntry], bot_open_id: str = "", *, only_missing=False) -> bool:
    bot_open_id = bot_open_id or current_bot()
    for entry in entries:
        if entry.is_bot and not entry.is_all and not _is_self(entry, bot_open_id):
            note_other_bot(entry.open_id)
    people = _storable(entries, bot_open_id)
    if not people:
        return False
    path = library_path()
    with _LOCK:
        try:
            current = _load(path)
        except _LibraryUnreadable:
            return False
        changed = False
        stamp = _now_iso()
        for entry in people:
            name = (entry.name or "").strip()
            previous = current.get(entry.open_id) or {}
            old_name = (previous.get("name") or "").strip()
            if only_missing and old_name not in {"", "未命名", entry.open_id}:
                continue
            if not name:
                if old_name:
                    continue
                name = "未命名"
            if old_name == name and previous.get("updated_at"):
                continue
            current[entry.open_id] = {"name": name, "updated_at": stamp}
            changed = True
        if not changed:
            return False
        _write(path, current)
        return True


def _write(path: Path, current: dict[str, dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def lookup_mentions(names: list[str]) -> str:
    """按显示名查本机见过的 open_id。同名未唯一时把这几个都交回来，调用方不要 @。"""
    wanted: list[str] = []
    for item in names or []:
        name = str(item or "").strip().lstrip("@")
        if name and name not in wanted:
            wanted.append(name)
    if not wanted:
        return "没有要查的名字。"
    with _LOCK:
        try:
            current = _load(library_path())
        except _LibraryUnreadable:
            return "人名库读不出来，这次没有查询。"
    lines: list[str] = []
    for name in wanted:
        hits = [open_id for open_id, record in current.items() if record.get("name") == name]
        if not hits:
            lines.append(f"{name}：没有见过这个人。")
        elif len(hits) == 1:
            lines.append(f"{name}：{hits[0]}")
        else:
            lines.append(f"{name}：同名未唯一，先不要 @。" + "、".join(hits))
    return "\n".join(lines)


def _one_line(value: str) -> str:
    text = " ".join((value or "").split())
    while " || " in text:
        text = text.replace(" || ", " / ")
    return text


def fit_aside(sender: str, body: str, names: str, *, limit: int = 4000) -> str:
    """旁白仍是一行。超长时先保住 || 后面的名字。"""
    body = _one_line(body)
    names = _one_line(names)
    prefix = f"{sender}: "
    marker = " || "
    if names and len(prefix) + len(marker) + len(names) > limit:
        room = limit - len(prefix) - len(marker)
        names = names[: max(room, 0)]
    suffix = f"{marker}{names}" if names else ""
    room = limit - len(prefix) - len(suffix)
    if room < 0:
        return (prefix + suffix)[:limit]
    return prefix + body[:room] + suffix
