from __future__ import annotations

import re
import time
from typing import Any

from bridge.config import workspace_switch_request

MENTION_RE = re.compile(r"@_(?:user_\d+|all)\s*")
LEADING_AT_RE = re.compile(r"^@\S+\s+")
_BOT_NAME_RE: re.Pattern[str] | None = None


def set_bot_name(name: str) -> None:
    """机器人名字里可能带空格，按接口返回的名字整段去掉正文里的 @机器人。"""
    global _BOT_NAME_RE
    parts = (name or "").split()
    _BOT_NAME_RE = re.compile("@" + r"\s*".join(re.escape(part) for part in parts) + r"\s*") if parts else None


RECONNECT_INITIAL_SEC = 2.0


# 开新对话只认这一个写法，和 config.json 的 new_chat_command。
NEW_CHAT_ALIASES = {"/newchat"}

# 整句就是要开话题时由桥直接开。带正文的仍交给模型，避免把要办的事吞掉。
OPEN_TOPIC_EXACT = {
    "开个话题",
    "开一个话题",
    "开话题",
    "新开话题",
    "新开一个话题",
    "单独开个话题",
    "单独开一个话题",
}


def bare_open_topic_request(text: str) -> bool:
    cleaned = normalize_user_text(text).strip("。.!！ ")
    return cleaned in OPEN_TOPIC_EXACT


def _other_message(value: str, message_id: str) -> bool:
    return value.startswith("om_") and len(value) > 4 and value != message_id


def topic_thread(message: Any) -> str:
    """话题里的回复返回话题号。没有话题号的引用回复、话题根本身都不在话题里，返回空。"""
    thread = str(getattr(message, "thread_id", "") or "").strip()
    if not thread.startswith("omt_"):
        return ""
    message_id = str(getattr(message, "message_id", "") or "")
    root = str(getattr(message, "root_id", "") or "").strip()
    parent = str(getattr(message, "parent_id", "") or "").strip()
    if _other_message(root, message_id) or _other_message(parent, message_id):
        return thread
    return ""


def message_in_known_topic(
    message: Any,
    *,
    known_threads: set[str] | None = None,
    topic_roots: set[str] | None = None,
) -> bool:
    """话题里的回复，话题号已登记，或话题根已登记（话题号还没接上）。"""
    thread = topic_thread(message)
    if not thread:
        return False
    root = str(getattr(message, "root_id", "") or "").strip()
    return thread in (known_threads or set()) or bool(root.startswith("om_") and root in (topic_roots or set()))


def normalize_user_text(text: str, keep_names: set[str] | None = None) -> str:
    cleaned = MENTION_RE.sub("", text or "")
    if _BOT_NAME_RE is not None:
        cleaned = _BOT_NAME_RE.sub("", cleaned)
    cleaned = cleaned.strip()
    kept = {item.strip() for item in (keep_names or set()) if item and item.strip()}
    matched = LEADING_AT_RE.match(cleaned)
    if matched:
        token = matched.group(0).strip()
        name = token[1:].strip() if token.startswith("@") else ""
        if name not in kept:
            cleaned = LEADING_AT_RE.sub("", cleaned)
    return cleaned.replace("／", "/").strip()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _coerce_ms(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value < 10_000_000_000:
        value *= 1000
    return value


def message_create_ms(message: Any, raw_event: Any = None) -> int | None:
    """飞书 create_time 是毫秒，有时以字符串下发，偶尔是秒。"""
    created = _coerce_ms(getattr(message, "create_time", None))
    if created is not None:
        return created
    event = raw_event.get("event") if isinstance(raw_event, dict) else None
    if not isinstance(event, dict):
        event = raw_event if isinstance(raw_event, dict) else None
    message_raw = event.get("message") if isinstance(event, dict) else None
    if isinstance(message_raw, dict):
        return _coerce_ms(message_raw.get("create_time"))
    return None


def is_new_chat_command(text: str, command: str) -> bool:
    cleaned = normalize_user_text(text)
    aliases = {item for item in NEW_CHAT_ALIASES if item}
    if command.strip():
        aliases.add(command.strip())
    return cleaned.lower() in {item.lower() for item in aliases}


SUPPORTED_TYPES = {
    "text",
    "post",
    "image",
    "file",
    "folder",
    "media",
    "audio",
    "sticker",
    "interactive",
    "merge_forward",
    "share_chat",
    "share_user",
}


STOP_ALIASES = {"/停止", "/stop", "/cancel", "停止", "停下", "停一下", "停止当前"}
# 只认这一个写法。
STOP_ALL_ALIASES = {"/stopall"}
USAGE_ALIASES = {"/用量", "/usage", "用量"}
STATUS_ALIASES = {"/状态", "/status", "状态"}
MODELS_ALIASES = {"/模型列表", "/models"}
RELOAD_ALIASES = {"/重载", "/reload", "重载规则"}
HELP_ALIASES = {"/帮助", "/help", "帮助"}
MODEL_PREFIXES = ("/模型", "/model")
WORKSPACE_PREFIXES = ("/工作区", "/workspace")
CLEAR_MODEL = {"默认", "清除", "reset", "default"}


def parse_command(text: str, *, is_new_chat) -> tuple[str, str] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    if is_new_chat(raw):
        return ("new", "")
    lowered = raw.lower()
    for prefix in MODEL_PREFIXES:
        if lowered == prefix:
            return ("model", "")
        lead = prefix + " "
        if lowered.startswith(lead):
            return ("model", raw[len(lead) :].strip())
    for prefix in WORKSPACE_PREFIXES:
        if lowered == prefix:
            return ("workspace", "")
        lead = prefix + " "
        if lowered.startswith(lead):
            return ("workspace", raw[len(lead) :].strip())
    switched = workspace_switch_request(raw)
    if switched:
        return ("workspace", switched)
    table = (
        ("stopall", STOP_ALL_ALIASES),
        ("stop", STOP_ALIASES),
        ("usage", USAGE_ALIASES),
        ("status", STATUS_ALIASES),
        ("models", MODELS_ALIASES),
        ("reload", RELOAD_ALIASES),
        ("help", HELP_ALIASES),
    )
    for name, aliases in table:
        if raw in aliases or lowered in aliases:
            return (name, "")
        # 只有带斜杠的停止可以带正文。「帮助 xxx」「状态 xxx」这类是用户的问题，不能吞成指令。
        for alias in aliases:
            if not (name in {"stop", "stopall"} and alias.startswith("/")):
                continue
            lead = alias + " "
            if raw.startswith(lead) or lowered.startswith(lead.lower()):
                return (name, raw[len(lead) :].strip())
    return None


def reply_mode_label(mode: str) -> str:
    if (mode or "").strip() == "group":
        return "群里直接回复"
    return "话题"


# 旧进度卡片上还留着停止按钮。点了不再停止，只提示改用指令。
STOP_BUTTON_RETIRED = "卡片上的停止已取消，请发送 /stop"
CARD_CLICK_MISSED = "没记下，请再点一次"


def stopped_followup(chat_type: str, *, timed_out: str = "") -> str:
    """停止或超时后告诉用户怎么继续。单聊直接留言，群和话题都要再 @。"""
    if (chat_type or "") in {"", "p2p"}:
        tail = "对话还在。直接留言会接着这个对话继续。"
    else:
        tail = "对话还在。之后 @ 我会接着这个对话继续。"
    if timed_out:
        return f"{timed_out}，已自动停止这一轮。{tail}"
    return f"这一轮已停止，{tail}"


def help_text() -> str:
    return (
        "单聊直接发消息，群聊和群话题里请 @ 我。仅处理管理员已授权的群和用户。群里 @所有人 不会触发回复。\n"
        "新群默认在话题里回复。每次在群里 @ 我都会另开话题，在原话题里 @ 我可以接着聊。管理员也能改成群内直接回复。\n"
        "同一对话的新留言会排队。单聊和话题各自保留上下文。\n"
        "/状态  查看后端、模型、工作区和排队情况\n"
        "/stop  停止当前任务，保留排队留言\n"
        "/stopall  停止当前任务并清空当前对话的队列\n"
        "/newchat  开新对话，之前的上下文不再带入\n"
        "/模型列表  查看当前后端的可用模型\n"
        "/模型 模型名  只改本对话的模型。发送 /模型 默认 可恢复默认设置\n"
        "/工作区  查看当前工作区。用 /工作区 别名 切换至已配置的工作区\n"
        "/重载  重新读取规则和工具设置\n"
        "以上操作根据发送者权限开放。切换后端或工作区后会新开对话。"
    )
