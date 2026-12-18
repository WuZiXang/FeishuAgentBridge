"""窗口群表显示哪些群。"""

from __future__ import annotations


def ordered_group_rows(
    session_ids: list[str],
    default_ids: list[str],
    reply_mode_ids: list[str],
    current: list[tuple[str, str]] | None,
) -> list[tuple[str, str]]:
    """返回 (群号, 群名)。

    current 为 None：还没从飞书取到所在群，沿用本机话题、群默认和回复方式里出现过的群，名字为空。
    current 为列表：只显示机器人当前所在的群，并带上群名。空列表表示当前一个群都没有。
    """
    if current is not None:
        rows: list[tuple[str, str]] = []
        seen: set[str] = set()
        for chat_id, name in current:
            chat_id = (chat_id or "").strip()
            if not chat_id or chat_id in seen:
                continue
            seen.add(chat_id)
            rows.append((chat_id, (name or "").strip()))
        rows.sort(key=lambda item: (item[1], item[0]))
        return rows
    ids = sorted(
        {
            (item or "").strip()
            for item in [*session_ids, *default_ids, *reply_mode_ids]
            if (item or "").strip()
        }
    )
    return [(chat_id, "") for chat_id in ids]


def parent_chat_id(item: dict) -> str:
    parent = str(item.get("feishu_chat_id") or "")
    chat = str(item.get("chat_id") or "")
    if parent:
        return parent
    if item.get("chat_type") in ("group", "topic", "p2p") and chat.startswith("oc_"):
        return chat
    return ""


def conversation_type(item: dict) -> str:
    kind = item.get("chat_type")
    if kind == "external":
        return "外部检查"
    if kind not in ("p2p", "group", "topic"):
        return "类型未知"
    chat = str(item.get("chat_id") or "")
    parent = parent_chat_id(item)
    topic = kind == "topic" or (chat != parent and (bool(parent) or chat.startswith(("om_", "omt_"))))
    if kind == "p2p":
        return "单聊话题" if topic else "单聊"
    return "群话题" if topic else "群聊"


def chat_membership_label(chat_type: str, feishu_chat_id: str, joined: bool | None, name: str = "") -> str:
    """优先显示实际群名。只有退出事件或成功同步的完整名单才能确认退群。"""
    if (chat_type or "") in {"", "p2p", "external"} or not str(feishu_chat_id or "").startswith("oc_"):
        return "—"
    if joined is False:
        return "已退群"
    return name or ("未同步" if joined is None else "群名未提供")
