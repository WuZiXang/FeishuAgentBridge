from __future__ import annotations

import re
import threading
import time
from typing import Any

from bridge.feishu.api_call import call_feishu
from bridge.feishu.cards import post_body
from bridge.feishu.media.history import history_excerpt, register_source
from bridge.feishu.media.parse import message_sender_open_id, parse_message
from bridge.feishu.media.quotes import fill_interactive_content, request_original_card
from bridge.feishu.rules import (
    SUPPORTED_TYPES,
    _coerce_ms,
    _now_ms,
    _other_message,
    message_create_ms,
    message_in_known_topic,
    topic_thread,
)

# 轮询循环的检查间隔。每个话题按自己的档位决定这一次要不要真的去拉消息，不到时间只做本地判断。
THREAD_POLL_SEC = 1.0
THREAD_POLL_LOOKBACK_MS = 5 * 60 * 1000
# 单聊和群聊都没有事件补推。长连接空档里漏掉的消息，靠补拉接回来。
# 单聊在自己的线程上，每个单聊隔这么久拉一次，一次只拉一个，不跟群抢连接。
P2P_POLL_SEC = 3.0
# 群聊只轮询已启用的群。间隔从每轮开始时计算。
GROUP_POLL_SEC = 5.0


# 话题轮询：越久没有新消息，轮询越慢；超过一天没有新消息就不再轮询，有人 @ 时会重新接上。
TOPIC_POLL_TIERS = ((2 * 3600 * 1000, 10.0), (24 * 3600 * 1000, 15.0))
TOPIC_RETIRE_MS = 24 * 3600 * 1000
POLL_PAGE_SIZE = 50
POLL_PAGE_CAP = 5
JOINED_GROUP_PAGE_SIZE = 100
JOINED_GROUP_MAX_PAGES = 20


def _joined_group_id(item: Any) -> str:
    """群列表里只收群。单聊和已解散的群不进补拉。"""
    chat_id = str(getattr(item, "chat_id", "") or "").strip()
    if not chat_id.startswith("oc_"):
        return ""
    mode = str(getattr(item, "chat_mode", "") or "").strip().lower()
    if mode == "p2p" or str(getattr(item, "p2p_target_id", "") or "").strip():
        return ""
    status = str(getattr(item, "chat_status", "") or "").strip().lower()
    if status.startswith("dissolved"):
        return ""
    return chat_id


def public_feishu_text(text: object) -> str:
    """日志里不带应用号和链接。"""
    value = re.sub(r"cli_[A-Za-z0-9]+", "cli_***", str(text))
    value = re.sub(r"https://\S+", "（链接）", value)
    return value[:300]


def fetch_poll_pages(fetch: Any, *, floor_ms: int) -> tuple[list[Any], bool]:
    """按创建时间从新到旧翻页。

    fetch(page_token) 返回 (items, has_more, next_token)。
    没有水位时只取一页，后面还有就不当作已经扫到头。
    有水位时翻到出现不新于水位的消息，或没有下一页。页数到顶还没到水位时，调用方不要推进水位。
    """
    token = ""
    seen_tokens: set[str] = set()
    collected: list[Any] = []
    cap = 1 if floor_ms <= 0 else POLL_PAGE_CAP
    for _ in range(cap):
        page, has_more, next_token = fetch(token)
        items = list(page or [])
        collected.extend(items)
        if floor_ms > 0 and any(_at_or_before(item, floor_ms) for item in items):
            return collected, True
        if not has_more:
            return collected, True
        if floor_ms <= 0 or not next_token or next_token in seen_tokens:
            return collected, False
        seen_tokens.add(next_token)
        token = next_token
    return collected, False


def _at_or_before(item: Any, floor_ms: int) -> bool:
    created = _coerce_ms(getattr(item, "create_time", None)) or 0
    return bool(created and created <= floor_ms)


def normalize_reply_mode_arg(mode: str) -> str:
    key = (mode or "").strip().lower().replace(" ", "").replace("_", "")
    if key in {"group", "群", "群回复", "直接回复", "群里直接回复", "群直接回复"}:
        return "group"
    if key in {"topic", "话题", "话题回复"}:
        return "topic"
    return ""


def aside_for_prompt(aside: str, sender_open_id: str, current_text: str) -> str:
    """没 @ 的话照常带上。只有发送者就是当前这句的人、正文又和当前这句相同，才去掉那一行。"""
    text = (aside or "").strip()
    sender = (sender_open_id or "").strip()
    current = " ".join((current_text or "").split())
    if not text or not sender or not current:
        return text
    lines = text.splitlines()
    header = ""
    body = lines
    if lines and lines[0].startswith("【话题里你还没被@的对话"):
        header = lines[0]
        body = lines[1:]
    prefix = f"{sender}: "
    kept: list[str] = []
    for line in body:
        payload = line[len(prefix) :] if line.startswith(prefix) else ""
        payload = payload.split(" || ", 1)[0]
        if payload and " ".join(payload.split()) == current:
            continue
        kept.append(line)
    if not kept:
        return ""
    if header:
        return header + "\n" + "\n".join(kept)
    return "\n".join(kept)


def topic_conv(message: Any, thread_to_conv: dict[str, str] | None = None) -> str:
    """这条消息所在话题的对话号。不在话题里返回空，见 topic_thread。"""
    thread_id = topic_thread(message)
    if not thread_id:
        return ""
    root = str(getattr(message, "root_id", "") or "").strip()
    mapped = str((thread_to_conv or {}).get(thread_id) or "")
    return mapped or (root if _other_message(root, str(getattr(message, "message_id", "") or "")) else thread_id)


def conversation_id(
    message: Any,
    thread_to_conv: dict[str, str] | None = None,
    *,
    reply_mode: str = "group",
) -> str:
    """话题里的消息一个话题一条对话。话题外：单聊和群里直接回复的群各走一条固定对话，群的话题回复里每条新消息自己一条。"""
    topic = topic_conv(message, thread_to_conv)
    if topic:
        return topic
    chat_id = str(getattr(message, "chat_id", "") or "")
    message_id = str(getattr(message, "message_id", "") or "")
    if str(getattr(message, "chat_type", "") or "") == "p2p" or (reply_mode or "group").strip() == "group":
        return chat_id or message_id
    return message_id or chat_id


def _iso_ms(raw: str) -> int | None:
    if not raw:
        return None
    try:
        from datetime import datetime

        return int(datetime.fromisoformat(raw).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def topic_poll_interval(age_ms: int) -> float:
    for limit, interval in TOPIC_POLL_TIERS:
        if age_ms < limit:
            return interval
    return TOPIC_POLL_TIERS[-1][1]


class TopicsMixin:
    def _session_id(self, data: Any) -> str:
        stamped = getattr(data, "_conv_id", None)
        if stamped:
            return str(stamped)
        return self._stamp_conversation(data)

    def _stamp_conversation(self, data: Any) -> str:
        message = data.event.message
        conv_id = conversation_id(
            message,
            self._thread_conv,
            reply_mode=self._message_reply_mode(message),
        )
        setattr(data, "_conv_id", conv_id)
        self._active_convs.add(conv_id)
        thread_id = str(getattr(message, "thread_id", "") or "").strip()
        feishu_chat = str(getattr(message, "chat_id", "") or "")
        if conv_id == feishu_chat:
            if str(getattr(message, "chat_type", "") or "") == "p2p":
                self._register_p2p_thread_root(message)
            return conv_id
        self._note_p2p_topic(message, conv_id)
        if thread_id.startswith("omt_"):
            since = message_create_ms(message, getattr(data, "_raw_event", None)) or _now_ms()
            self._remember_thread(
                conv_id,
                thread_id,
                str(message.chat_id or ""),
                str(message.chat_type or "group"),
                since_ms=since,
            )
        return conv_id

    def _remember_thread(
        self,
        conv_id: str,
        thread_id: str,
        feishu_chat_id: str,
        chat_type: str,
        *,
        since_ms: int,
        active_ms: int | None = None,
    ) -> None:
        thread_id = (thread_id or "").strip()
        conv_id = (conv_id or "").strip()
        if not thread_id.startswith("omt_") or not conv_id:
            return
        if not self._poll_allowed(chat_type, feishu_chat_id):
            return
        if self._topic_was_closed(conv_id) or self._group_has_left(feishu_chat_id, chat_type):
            return
        with self._thread_lock:
            self._thread_conv[thread_id] = conv_id
            self._conv_thread[conv_id] = thread_id
            self._conv_meta[conv_id] = {
                "chat_id": feishu_chat_id,
                "chat_type": chat_type or "group",
            }
            previous = self._thread_since.get(thread_id)
            if previous is None or since_ms < previous:
                self._thread_since[thread_id] = since_ms
        self._touch_thread(thread_id, since_ms if active_ms is None else active_ms)
        session = self.store.get(conv_id)
        # 只在话题号或群号变化时写回，避免每次登记都刷新 updated_at。
        if session and (
            str(session.get("thread_id") or "") != thread_id
            or (feishu_chat_id and str(session.get("feishu_chat_id") or "") != feishu_chat_id)
        ):
            self.store.upsert(
                conv_id,
                thread_id=thread_id,
                feishu_chat_id=feishu_chat_id or None,
            )

    def _forget_thread(self, conv_id: str) -> None:
        self._active_convs.discard(conv_id)
        thread_id = self._conv_thread.pop(conv_id, None)
        self._conv_meta.pop(conv_id, None)
        if not thread_id:
            return
        self._drop_thread_poll_state(thread_id)

    def _drop_thread_poll_state(self, thread_id: str) -> None:
        with self._thread_lock:
            self._thread_conv.pop(thread_id, None)
            self._thread_since.pop(thread_id, None)
            self._thread_polled.pop(thread_id, None)
            self._thread_active.pop(thread_id, None)
            self._thread_next_poll.pop(thread_id, None)
            self._thread_dormant.discard(thread_id)

    def _touch_thread(self, thread_id: str, at_ms: int) -> None:
        """记下这个话题最后一条消息的时间。有新消息时唤醒休眠的话题，下一轮立刻轮询。"""
        if not at_ms:
            return
        with self._thread_lock:
            if at_ms <= self._thread_active.get(thread_id, 0):
                return
            self._thread_active[thread_id] = at_ms
            self._thread_next_poll.pop(thread_id, None)
            woke = thread_id in self._thread_dormant
            self._thread_dormant.discard(thread_id)
            conv_id = self._thread_conv.get(thread_id, "")
        if woke:
            self._emit(f"话题有新消息，恢复轮询 thread={thread_id}")
        if conv_id:
            self.store.note_message_at(conv_id, at_ms)

    def _thread_busy(self, conv_id: str) -> bool:
        if self.runtime.is_running(conv_id):
            return True
        with self._lane_lock:
            if conv_id in self._lane_alive:
                return True
        gate = self._current_gate(conv_id)
        return bool(gate and gate.pending())

    def _retire_thread(self, thread_id: str, conv_id: str) -> bool:
        """超过一天没有新消息的话题转入休眠，不再轮询。

        话题和对话的对应关系保留，路由、是否算已知话题都和原来一样；话题里有更新的消息时自动恢复轮询。
        轮询起点和最后消息时间也保留：唤醒后不会重放旧消息，旧时间也唤醒不了它。
        """
        if self._thread_busy(conv_id):
            return False
        with self._thread_lock:
            active = self._thread_active.get(thread_id) or self._thread_since.get(thread_id) or _now_ms()
            if thread_id not in self._thread_conv or _now_ms() - active < TOPIC_RETIRE_MS:
                return False
            self._thread_dormant.add(thread_id)
        self._emit(f"话题超过 1 天没有新消息，停止轮询 thread={thread_id} conv={conv_id}")
        return True

    def _restore_active_ms(self, conv_id: str, session: dict[str, Any] | None = None) -> int:
        """重启后话题最后一条消息的时间。没有会话记录的话题按很久以前算，启动后直接休眠。"""
        if session is None:
            session = self.store.get(conv_id) if conv_id else None
        if not session:
            return 1
        recorded = self.store.last_message_at(conv_id)
        if recorded:
            return recorded
        return _iso_ms(str(session.get("updated_at") or "")) or 1

    def group_reply_mode(self, feishu_chat_id: str) -> str:
        return self.store.get_group_reply_mode(feishu_chat_id)

    def _message_reply_mode(self, message: Any) -> str:
        chat_type = str(getattr(message, "chat_type", "") or "")
        if chat_type == "":
            return "topic"
        if chat_type == "p2p":
            return "group"
        return self.group_reply_mode(str(getattr(message, "chat_id", "") or ""))

    def set_group_reply_mode(self, feishu_chat_id: str, mode: str) -> str:
        """按群切换回复方式。两种方式下，话题里没 @ 都只记录、不回复。群回复不再把新的 @ 开成话题。"""
        feishu_chat_id = (feishu_chat_id or "").strip()
        if not feishu_chat_id:
            raise ValueError("没有群号")
        normalized = "group" if (mode or "").strip() == "group" else "topic"
        current = self.group_reply_mode(feishu_chat_id)
        self.store.set_group_reply_mode(feishu_chat_id, normalized)
        if normalized == "group":
            if current != "group":
                return (
                    "这个群已改为群里直接回复。\n"
                    "群里的 @ 走群自己的一条对话，回复出现在群里，不再自动新开话题。\n"
                    "已经开着的话题仍是各自的对话。话题里接着说也要 @ 才会回复，没 @ 的话只记下来。\n"
                    "有人明确要求再开一个话题时，那是一条新对话。"
                )
            return (
                "这个群已经是群里直接回复。"
                "群里的 @ 走群自己的一条对话，回复出现在群里。已经开着的话题里也要 @ 才会回复。"
                "再开话题会新开一条对话。"
            )
        self._restore_threads_for_group(feishu_chat_id)
        self._restore_saved_topics(feishu_chat_id)
        if current == "topic":
            return "这个群已经是话题回复。@ 我之后回复进话题，话题里接着说也要 @。"
        return "这个群已改回话题回复。@ 我之后回复进话题，话题里接着说也要 @。"

    def _agent_set_reply_mode(self, feishu_chat_id: str, chat_type: str, mode: str) -> str:
        if (chat_type or "") == "p2p":
            return "单聊主对话固定是直接回复。要单独开一个话题直接说，没有改回复方式。"
        normalized = normalize_reply_mode_arg(mode)
        if not normalized:
            return "没有改。只能改成话题回复，或群里直接回复。"
        try:
            return self.set_group_reply_mode(feishu_chat_id, normalized)
        except Exception as exc:
            return f"没有改：{exc}"

    def _agent_open_topic(
        self,
        conv_id: str,
        feishu_chat_id: str,
        message_id: str,
        thread_id: str,
        chat_type: str,
    ) -> str:
        p2p = (chat_type or "") == "p2p"
        in_topic = thread_id.startswith("omt_") and thread_id in self._thread_conv
        own_lane = conv_id.startswith("om_") and conv_id != (feishu_chat_id or "").strip()
        if p2p and (in_topic or own_lane):
            return (
                "这条已经在单聊话题里，回复会留在这个话题。"
                "这是话题自己的对话，不要并进单聊主对话。请继续处理用户的问题。"
            )
        if not p2p and in_topic:
            return "这条已经在话题里，回复会留在这个话题。这是话题自己的对话，不要并进群对话。请继续处理用户的问题。"
        if not p2p and self.group_reply_mode(feishu_chat_id) != "group":
            return "这个群当前就是话题回复，这句会开进它自己的新话题。请继续处理用户的问题。"
        root = (message_id or "").strip()
        if not root.startswith("om_"):
            return "没有拿到这句消息的编号，没能单独开话题。请继续在当前对话里处理。"
        self._pending_new_topic[conv_id] = root
        self._topic_roots.add(root)
        self._topic_root_group[root] = feishu_chat_id
        self.store.add_group_topic(
            feishu_chat_id,
            root_id=root,
            conv_id=root,
            chat_type="p2p" if p2p else "group",
        )
        self.runtime.request_cancel(conv_id)
        if p2p:
            return (
                "已记下：这句单独开一个新话题，是一条新的对话，不并进单聊的主对话。"
                "本轮在主对话里停止，不要回答问题，也不要把内容写进主对话回复。"
                "桥会在新话题里重新处理这句。之后单聊里的普通留言仍走原来那一条。"
            )
        return (
            "已记下：这句单独开一个新话题，是一条新的对话，不并进群的固定对话。"
            "本轮在群对话里停止，不要回答问题，也不要把内容写进群回复。"
            "桥会在新话题里重新处理这句。群里之后的 @ 仍走群那一条固定对话。"
        )

    def _spawn_topic_from_group(self, data: Any, group_conv_id: str, root_id: str, text: str) -> None:
        """主对话里要求开话题时，答案只进新话题。原来那条对话不保留这句的处理结果。"""
        self.store.pop_last_turn(group_conv_id, role="user")
        self.store.upsert(group_conv_id, status="idle", last_result="这句已改到新话题。")
        self._mark_status(group_conv_id, "这句已单独开成新话题，在话题里处理。", running=False)
        setattr(data, "_conv_id", root_id)
        self._active_convs.add(root_id)
        self._force_topic.add(root_id)
        feishu_chat = str(getattr(data.event.message, "chat_id", "") or "")
        chat_type = str(getattr(data.event.message, "chat_type", "") or "")
        self._topic_roots.add(root_id)
        if feishu_chat:
            self._topic_root_group[root_id] = feishu_chat
            self.store.add_group_topic(
                feishu_chat,
                root_id=root_id,
                conv_id=root_id,
                chat_type=chat_type if chat_type in {"p2p", "group"} else "",
            )
        if chat_type == "p2p":
            self._carry_p2p_topic_session(group_conv_id, root_id, feishu_chat)
        self._enqueue(
            root_id,
            data,
            (text or "").strip() or None,
            quiet=True,
            fresh_agent=True,
            replay=True,
        )
        self._emit(f"对话 {group_conv_id} 的这句改到新话题 {root_id}")

    def _take_bare_open_topic(self, data: Any, conv_id: str, text: str) -> bool:
        """整句只是要开话题时直接开，不交给模型。模型曾把单聊答成开不了。"""
        message = data.event.message
        self._agent_open_topic(
            conv_id,
            str(getattr(message, "chat_id", "") or ""),
            str(getattr(message, "message_id", "") or ""),
            str(getattr(message, "thread_id", "") or ""),
            str(getattr(message, "chat_type", "") or ""),
        )
        pending = self._pending_new_topic.pop(conv_id, None)
        if not pending:
            return False
        self._spawn_topic_from_group(data, conv_id, pending, text)
        return True

    def _note_p2p_topic(self, message: Any, conv_id: str) -> None:
        """单聊话题里的消息把这个话题登记下来。主对话不收这些消息的正文。"""
        feishu_chat = str(getattr(message, "chat_id", "") or "").strip()
        if str(getattr(message, "chat_type", "") or "") != "p2p" or not feishu_chat or conv_id == feishu_chat:
            return
        message_id = str(getattr(message, "message_id", "") or "").strip()
        root = str(getattr(message, "root_id", "") or "").strip()
        thread_id = str(getattr(message, "thread_id", "") or "").strip()
        topic_root = root if root.startswith("om_") and root != message_id else ""
        if not topic_root and conv_id.startswith("om_"):
            topic_root = conv_id
        new_root = bool(topic_root) and topic_root not in self._topic_roots
        new_thread = thread_id.startswith("omt_") and thread_id not in self._thread_conv
        if topic_root:
            self._topic_roots.add(topic_root)
            self._topic_root_group[topic_root] = feishu_chat
        if new_root or new_thread:
            self.store.add_group_topic(
                feishu_chat,
                thread_id=thread_id,
                root_id=topic_root,
                conv_id=conv_id,
                chat_type="p2p",
            )
        self._carry_p2p_topic_session(feishu_chat, conv_id, feishu_chat)

    def _register_p2p_thread_root(self, message: Any, feishu_chat: str = "") -> None:
        """主对话上的话题根留在主对话。话题号登记到这根自己的对话，方便补拉回复。"""
        thread_id = str(getattr(message, "thread_id", "") or "").strip()
        message_id = str(getattr(message, "message_id", "") or "").strip()
        feishu_chat = (feishu_chat or str(getattr(message, "chat_id", "") or "")).strip()
        if topic_thread(message):
            return
        if not thread_id.startswith("omt_") or not message_id.startswith("om_") or not feishu_chat:
            return
        mapped = str(self._thread_conv.get(thread_id) or "")
        if mapped and mapped != message_id:
            return
        self._topic_roots.add(message_id)
        self._topic_root_group[message_id] = feishu_chat
        if mapped == message_id:
            return
        since = message_create_ms(message, None) or _now_ms()
        self._remember_thread(message_id, thread_id, feishu_chat, "p2p", since_ms=since)
        self.store.add_group_topic(
            feishu_chat,
            thread_id=thread_id,
            root_id=message_id,
            conv_id=message_id,
            chat_type="p2p",
        )
        self._carry_p2p_topic_session(feishu_chat, message_id, feishu_chat)

    def _carry_p2p_topic_session(self, parent_id: str, root_id: str, feishu_chat_id: str) -> None:
        """单聊新话题沿用主对话的目录、模式和模型。不读群默认目录。已经有自己的设置就不再覆盖。"""
        existing = self.store.get(root_id) or {}
        if any(str(existing.get(key) or "").strip() for key in ("workspace", "mode", "model_override")):
            return
        parent = self.store.get(parent_id) or {}
        workspace = str(parent.get("workspace") or "").strip()
        mode = str(parent.get("mode") or "").strip()
        backend, _ = self._agent_summary(parent, feishu_chat_id)
        model = self._session_model(parent, backend)
        if not workspace and not mode and not model:
            return
        self.store.upsert(
            root_id,
            chat_type="p2p",
            feishu_chat_id=feishu_chat_id or None,
            workspace=workspace or None,
            mode=mode or None,
            model_override=model or None,
            model_backend=backend if model else None,
        )

    def _topic_was_closed(self, conv_id: str) -> bool:
        return str((self.store.get(conv_id) or {}).get("status") or "") == "已退出"

    def _group_has_left(self, feishu_chat_id: str, chat_type: str) -> bool:
        """已经退出、或所在群名单里不再有的群。单聊不算。"""
        if (chat_type or "") == "p2p" or not (feishu_chat_id or "").startswith("oc_"):
            return False
        with self._thread_lock:
            if feishu_chat_id in self._left_ids:
                return True
            return bool(self._joined_groups_ok and feishu_chat_id not in self._joined_group_ids)

    def _group_topic_conv_ids(self, feishu_chat_id: str) -> list[str]:
        """这个群里要关掉的话题。群自己那条固定对话和单聊话题不算。"""
        found: list[str] = []

        def add(conv_id: str) -> None:
            conv_id = (conv_id or "").strip()
            if not conv_id or conv_id == feishu_chat_id or conv_id in found:
                return
            found.append(conv_id)

        for conv_id, meta in list(self._conv_meta.items()):
            meta = meta or {}
            if str(meta.get("chat_type") or "") == "p2p":
                continue
            if str(meta.get("chat_id") or "") != feishu_chat_id:
                continue
            add(conv_id)
        for item in self.store.list_sessions():
            if str(item.get("chat_type") or "") in {"", "p2p", "external"}:
                continue
            if str(item.get("feishu_chat_id") or "") != feishu_chat_id:
                continue
            conv_id = str(item.get("chat_id") or "")
            thread_id = str(item.get("thread_id") or "")
            if thread_id.startswith("omt_") or conv_id.startswith("om_"):
                add(conv_id)
        for topic in self.store.list_group_topics().get(feishu_chat_id, []):
            if str(topic.get("chat_type") or "") == "p2p":
                continue
            for key in ("conv_id", "root_id"):
                add(str(topic.get(key) or ""))
        return found

    def _close_group_topics(self, feishu_chat_id: str) -> None:
        """退群后停止这个群的话题。会话记录留着，群默认目录和回复方式不动。"""
        feishu_chat_id = (feishu_chat_id or "").strip()
        if not feishu_chat_id:
            return
        conv_ids = self._group_topic_conv_ids(feishu_chat_id)
        # 群自己那条固定对话不关、会话记录不动（再进群还接着用），但正在跑的一轮和排着的留言一样要停：
        # 结果已经发不回这个群了。
        halted = conv_ids + [feishu_chat_id]
        cancel = getattr(self.runtime, "request_cancel", None)
        if cancel is not None:
            for conv_id in halted:
                cancel(conv_id, wait=False)
        with self._lane_lock:
            for conv_id in halted:
                self._queues.pop(conv_id, None)
                # 已经从队列取出、还在补引用或下附件的那一轮，不在队列里，后端也还不知道它，取消打不中。
                # 和 /stopall 一样记一次停止，它在交给模型之前会自己放下。
                self._halt[conv_id] = self._halt.get(conv_id, 0) + 1
        self._forget_threads_for_group(feishu_chat_id)
        for thread_id, conv_id in list(self._thread_conv.items()):
            if conv_id in conv_ids:
                self._drop_thread_poll_state(thread_id)
        for conv_id in conv_ids:
            self._active_convs.discard(conv_id)
            self._conv_thread.pop(conv_id, None)
            self._conv_meta.pop(conv_id, None)
        for root, owner in list(self._topic_root_group.items()):
            if owner == feishu_chat_id:
                self._topic_roots.discard(root)
                self._topic_root_group.pop(root, None)
        self.store.clear_group_topics(feishu_chat_id)
        for conv_id in conv_ids:
            session = self.store.get(conv_id) or {}
            if not session:
                continue
            if not str(session.get("thread_id") or "") and str(session.get("status") or "") == "已退出":
                continue
            self.store.upsert(conv_id, status="已退出", clear_thread_id=True)

    def _close_left_group_topics(self, joined: set[str]) -> None:
        """所在群列表已经拉成功时，不在名单里的群话题关掉。单聊话题不在这批里。"""
        owners: set[str] = set()
        for item in self.store.list_sessions():
            if str(item.get("chat_type") or "") in {"", "p2p", "external"}:
                continue
            feishu = str(item.get("feishu_chat_id") or "")
            conv_id = str(item.get("chat_id") or "")
            thread_id = str(item.get("thread_id") or "")
            if not feishu.startswith("oc_") or feishu in joined:
                continue
            if thread_id.startswith("omt_") or conv_id.startswith("om_"):
                owners.add(feishu)
        for feishu, topics in self.store.list_group_topics().items():
            if not feishu.startswith("oc_") or feishu in joined:
                continue
            if any(str(topic.get("chat_type") or "") != "p2p" for topic in topics):
                owners.add(feishu)
        for conv_id, meta in list(self._conv_meta.items()):
            meta = meta or {}
            if str(meta.get("chat_type") or "") == "p2p":
                continue
            feishu = str(meta.get("chat_id") or "")
            if feishu.startswith("oc_") and feishu not in joined and conv_id != feishu:
                owners.add(feishu)
        if not owners:
            return
        for feishu in owners:
            self._close_group_topics(feishu)
        self._notify_sessions()

    def _forget_threads_for_group(self, feishu_chat_id: str) -> None:
        feishu_chat_id = (feishu_chat_id or "").strip()
        if not feishu_chat_id:
            return
        conv_ids = {
            conv_id
            for conv_id, meta in list(self._conv_meta.items())
            if str((meta or {}).get("chat_id") or "") == feishu_chat_id
            and str((meta or {}).get("chat_type") or "") != "p2p"
            and conv_id != feishu_chat_id
        }
        for thread_id, conv_id in list(self._thread_conv.items()):
            if conv_id in conv_ids:
                self._drop_thread_poll_state(thread_id)
        for conv_id in conv_ids:
            self._active_convs.discard(conv_id)
            self._conv_thread.pop(conv_id, None)
            self._conv_meta.pop(conv_id, None)

    def _restore_saved_topics(self, feishu_chat_id: str | None = None) -> None:
        since = self._accept_after_ms or _now_ms()
        wanted = (feishu_chat_id or "").strip()
        for chat_id, topics in self.store.list_group_topics().items():
            if wanted and chat_id != wanted:
                continue
            for topic in topics:
                root_id = str(topic.get("root_id") or "")
                thread_id = str(topic.get("thread_id") or "")
                conv_id = str(topic.get("conv_id") or "") or chat_id
                if str((self.store.get(conv_id) or {}).get("status") or "") == "已退出":
                    continue
                if root_id.startswith("om_"):
                    self._topic_roots.add(root_id)
                    self._topic_root_group[root_id] = chat_id
                if thread_id.startswith("omt_") and conv_id:
                    self._active_convs.add(conv_id)
                    active = self._restore_active_ms(conv_id)
                    remembered = str(topic.get("chat_type") or "").strip()
                    if remembered not in {"p2p", "group"}:
                        session = self.store.get(conv_id)
                        remembered = str((session or {}).get("chat_type") or "").strip()
                    if remembered not in {"p2p", "group"}:
                        remembered = "group"
                    self._remember_thread(
                        conv_id,
                        thread_id,
                        chat_id,
                        remembered,
                        since_ms=since,
                        active_ms=active,
                    )

    def _restore_threads_for_group(self, feishu_chat_id: str) -> None:
        since = _now_ms()
        for item in self.store.list_sessions():
            if str(item.get("feishu_chat_id") or "") != feishu_chat_id:
                continue
            if str(item.get("status") or "") == "已退出":
                continue
            thread_id = str(item.get("thread_id") or "")
            conv_id = str(item.get("chat_id") or "")
            if not thread_id.startswith("omt_") or not conv_id:
                continue
            self._active_convs.add(conv_id)
            active = self._restore_active_ms(conv_id, item)
            self._remember_thread(
                conv_id,
                thread_id,
                feishu_chat_id,
                str(item.get("chat_type") or "group"),
                since_ms=since,
                active_ms=active,
            )

    def _restore_threads(self) -> None:
        since = self._accept_after_ms or _now_ms()
        for item in self.store.list_sessions():
            thread_id = str(item.get("thread_id") or "")
            conv_id = str(item.get("chat_id") or "")
            if str(item.get("status") or "") == "已退出":
                continue
            if conv_id:
                self._active_convs.add(conv_id)
            if not thread_id.startswith("omt_") or not conv_id:
                continue
            active = self._restore_active_ms(conv_id, item)
            self._remember_thread(
                conv_id,
                thread_id,
                str(item.get("feishu_chat_id") or ""),
                str(item.get("chat_type") or "group"),
                since_ms=since,
                active_ms=active,
            )
        self._restore_saved_topics()

    def _start_topic_poll(self) -> None:
        generation = self._ws_generation
        if not (
            self._poll_thread is not None
            and self._poll_thread.is_alive()
            and self._poll_generation == generation
        ):
            self._poll_generation = generation
            self._poll_thread = threading.Thread(
                target=self._poll_loop,
                args=(generation,),
                name="feishu_topic_poll",
                daemon=True,
            )
            self._poll_thread.start()
        self._start_p2p_poll(generation)

    def _start_p2p_poll(self, generation: int) -> None:
        thread = self._p2p_poll_thread
        if thread is not None and thread.is_alive() and self._p2p_poll_generation == generation:
            return
        self._p2p_poll_generation = generation
        self._p2p_poll_thread = threading.Thread(
            target=self._p2p_poll_loop,
            args=(generation,),
            name="feishu_p2p_poll",
            daemon=True,
        )
        self._p2p_poll_thread.start()

    def _poll_loop(self, generation: int) -> None:
        """跟着这次启动走。长连接重连的空档里 _running 会短暂为假，这时跳过本次，不退出。

        单聊不在这条循环里。它自己的线程用另一条连接拉，避免被整轮群扫描挡住。
        """
        while self._want_running and self._ws_generation == generation:
            try:
                self._poll_threads_once()
            except Exception as exc:
                self._emit(f"话题轮询失败: {exc}")
            try:
                self._poll_group_once()
            except Exception as exc:
                self._emit(f"群聊补拉失败: {exc}")
            self._retry_agent_cleanup()
            self._maybe_cleanup_inbox()
            if not self._interruptible_sleep(THREAD_POLL_SEC):
                return

    def _p2p_poll_loop(self, generation: int) -> None:
        """单聊补拉。一次只拉一个到点的单聊，不占用群那条连接。"""
        from bridge.feishu.http_pool import bind_p2p_transport

        bind_p2p_transport()
        while self._want_running and self._ws_generation == generation:
            try:
                self._poll_one_p2p()
            except Exception as exc:
                self._emit(f"单聊补拉失败: {exc}")
            if not self._interruptible_sleep(self._p2p_sleep_sec()):
                return

    def _p2p_chat_ids(self) -> list[str]:
        chats: list[str] = []
        for chat_id in self.store.list_p2p_chat_ids():
            if chat_id not in chats and self._direct_chat_allowed(chat_id):
                chats.append(chat_id)
        return chats

    def _p2p_sleep_sec(self) -> float:
        chats = self._p2p_chat_ids()
        if not chats:
            return 1.0
        nxt = min(self._p2p_due.get(chat_id, 0.0) for chat_id in chats)
        return min(1.0, max(0.05, nxt - time.monotonic()))

    def _poll_one_p2p(self) -> None:
        """拉最久没拉、并且已经到点的那一个单聊。没到点就什么都不请求。"""
        client = self._lark_client
        if client is None or not self._running:
            return
        now = time.monotonic()
        chats = self._p2p_chat_ids()
        due = [chat_id for chat_id in chats if now >= self._p2p_due.get(chat_id, 0.0)]
        if not due:
            return
        chat_id = min(due, key=lambda item: (self._p2p_due.get(item, 0.0), chats.index(item)))
        self._p2p_due[chat_id] = now + P2P_POLL_SEC
        self._poll_p2p_chat(client, chat_id)

    def _load_poll_pages(
        self,
        client: Any,
        *,
        container_id_type: str,
        container_id: str,
        floor_ms: int,
    ) -> tuple[list[Any], bool]:
        from lark_oapi.api.im.v1 import ListMessageRequest

        def fetch(page_token: str) -> tuple[list[Any], bool, str]:
            builder = request_original_card(
                ListMessageRequest.builder()
                .container_id_type(container_id_type)
                .container_id(container_id)
                .page_size(POLL_PAGE_SIZE)
                .sort_type("ByCreateTimeDesc")
                .with_sender_name(True)
            )
            if page_token:
                builder = builder.page_token(page_token)
            request = builder.build()
            response = call_feishu(self, lambda: client.im.v1.message.list(request))
            if not response.success() or response.data is None:
                code = getattr(response, "code", "")
                msg = getattr(response, "msg", "")
                raise RuntimeError(f"code={code} msg={msg}")
            data = response.data
            items = list(getattr(data, "items", None) or [])
            has_more = bool(getattr(data, "has_more", False))
            next_token = str(getattr(data, "page_token", "") or "")
            return items, has_more, next_token

        return fetch_poll_pages(fetch, floor_ms=floor_ms)

    def _poll_threads_once(self) -> None:
        client = self._lark_client
        if client is None or not self._running:
            return

        for thread_id, conv_id in list(self._thread_conv.items()):
            if not self._running:
                return
            if thread_id in self._thread_dormant:
                continue
            meta = self._conv_meta.get(conv_id) or {}
            chat_id = str(meta.get("chat_id") or "")
            if not self._poll_allowed(meta.get("chat_type"), chat_id):
                continue
            now_ms = _now_ms()
            active = self._thread_active.get(thread_id) or self._thread_since.get(thread_id) or now_ms
            age = now_ms - active
            if age >= TOPIC_RETIRE_MS and self._retire_thread(thread_id, conv_id):
                continue
            age = min(age, TOPIC_RETIRE_MS - 1)
            mono = time.monotonic()
            if mono < self._thread_next_poll.get(thread_id, 0.0):
                continue
            self._thread_next_poll[thread_id] = mono + topic_poll_interval(age)
            # 去重缓存一小时过期。轮询起点只往后推，已经拉过的旧消息不会在缓存过期后再处理一遍。
            since = max(self._thread_since.get(thread_id, 0), self._thread_polled.get(thread_id, 0))
            newest = 0
            try:
                items, reached = self._load_poll_pages(
                    client,
                    container_id_type="thread",
                    container_id=thread_id,
                    floor_ms=since,
                )
            except Exception as exc:
                text = str(exc)
                self._warn_topic_poll(
                    thread_id,
                    conv_id,
                    f"拉取话题失败 {thread_id}: {text}",
                    missing_scope="230027" in text,
                )
                continue
            self._poll_warned = False
            accepted = self._context_filter(chat_id)
            latest = max((_coerce_ms(getattr(item, "create_time", None)) or 0 for item in items if accepted(item)),
                         default=0)
            if latest and thread_id in self._thread_conv:
                self._touch_thread(thread_id, latest)
            for item in items:
                created = _coerce_ms(getattr(item, "create_time", None)) or 0
                if since and created and created < since:
                    continue
                newest = max(newest, created)
                if not accepted(item):
                    continue
                sender = getattr(item, "sender", None)
                if self._own_listed_sender(sender):
                    continue
                message_id = str(getattr(item, "message_id", "") or "")
                feishu_chat = chat_id
                if not message_id or self._already_seen(feishu_chat, message_id):
                    continue
                msg_type = str(getattr(item, "msg_type", "") or "")
                if msg_type and msg_type not in SUPPORTED_TYPES:
                    continue
                body = getattr(item, "body", None)
                content = str(getattr(body, "content", "") or "{}")
                shim = self._topic_event(
                    item,
                    content=content,
                    msg_type=msg_type or "text",
                    feishu_chat=feishu_chat,
                    chat_type=str(meta.get("chat_type") or "group"),
                    thread_id=thread_id,
                )
                # 话题根本身不在话题里，来时已经在话题外处理过。
                if thread_id not in self._thread_conv or not topic_thread(shim.event.message):
                    continue
                self._on_message(shim)
            if reached and newest and self._running and thread_id in self._thread_conv:
                # 最近几分钟留着回看，晚到的消息还能拉到；更早的一律不再拉，避免缓存过期后重放。
                floor = min(newest + 1, _now_ms() - THREAD_POLL_LOOKBACK_MS)
                self._thread_polled[thread_id] = max(self._thread_polled.get(thread_id, 0), floor)

    def _poll_p2p_once(self) -> None:
        """单聊长连接不补推。接通后把没见过的新消息收进来。

        名单包含已经 /newchat 关掉的单聊。活动会话没了也要继续拉，下一条才能建起新的一代。
        """
        client = self._lark_client
        if client is None or not self._running:
            return
        now = time.monotonic()
        if now < getattr(self, "_p2p_next_poll", 0.0):
            return
        self._p2p_next_poll = now + P2P_POLL_SEC
        for chat_id in self._p2p_chat_ids():
            self._poll_p2p_chat(client, chat_id)

    def _poll_p2p_chat(self, client: Any, chat_id: str) -> None:
        self._poll_listed_chat(
            client,
            chat_id,
            chat_type="p2p",
            covered_map=self._p2p_polled,
            denied_attr="_p2p_poll_denied",
            label="单聊",
        )

    def _poll_group_once(self) -> None:
        """窗口可单独刷新群列表。没有启用任何群时，不发起后台群轮询。"""
        if not getattr(self.config, "allowed_chat_ids", None):
            return
        client = self._lark_client
        if client is None or not self._running:
            return
        now = time.monotonic()
        if now < getattr(self, "_group_next_poll", 0.0):
            return
        self._group_next_poll = now + GROUP_POLL_SEC
        self._refresh_joined_groups(client)
        for chat_id in self._known_group_chat_ids():
            self._poll_group_chat(client, chat_id)

    def _on_bot_added(self, data: Any) -> None:
        """进群事件先记下群号，不自动启用该群。"""
        if self._remember_joined_group(self._event_chat_id(data)):
            self._notify_sessions()

    def _on_bot_deleted(self, data: Any) -> None:
        chat_id = self._event_chat_id(data)
        if not chat_id:
            return
        self.clear_chat_memory(chat_id, "机器人被移出群")
        kept_topics = [
            topic
            for topic in self.store.list_group_topics().get(chat_id, [])
            if str(topic.get("chat_type") or "") != "p2p"
        ]
        if (
            not self._drop_joined_group(chat_id, suppress=True)
            and not self._group_topic_conv_ids(chat_id)
            and not kept_topics
        ):
            return
        self._close_group_topics(chat_id)
        self._notify_sessions()

    def _event_chat_id(self, data: Any) -> str:
        event = getattr(data, "event", None)
        return str(getattr(event, "chat_id", "") or "").strip()

    def _remember_joined_group(self, chat_id: str) -> bool:
        chat_id = (chat_id or "").strip()
        if not chat_id.startswith("oc_"):
            return False
        with self._thread_lock:
            self._left_ids.discard(chat_id)
            if chat_id in self._joined_group_ids:
                return False
            self._join_seq += 1
            self._join_token[chat_id] = self._join_seq
            self._joined_group_ids.append(chat_id)
            self._joined_group_names.setdefault(chat_id, "")
        return True

    def _drop_joined_group(self, chat_id: str, *, suppress: bool) -> bool:
        chat_id = (chat_id or "").strip()
        if not chat_id:
            return False
        with self._thread_lock:
            if suppress:
                self._left_ids.add(chat_id)
                self._left_generation += 1
            existed = chat_id in self._joined_group_ids or chat_id in self._joined_group_names
            self._joined_group_ids = [item for item in self._joined_group_ids if item != chat_id]
            self._joined_group_names.pop(chat_id, None)
        return existed

    def group_still_joined(self, feishu_chat_id: str) -> bool | None:
        """还在这个群里返回 True，已经不在返回 False。所在群名单还没取到返回 None。"""
        key = (feishu_chat_id or "").strip()
        if not key.startswith("oc_"):
            return None
        with self._thread_lock:
            if key in self._left_ids:
                return False
            if not self._joined_groups_ok:
                return None
            return key in self._joined_group_ids

    def group_display_name(self, chat_id: str) -> str:
        with self._thread_lock:
            current = self._joined_group_names.get(chat_id, "")
        return current or self.store.get_group_name(chat_id)

    def current_groups(self) -> list[tuple[str, str]] | None:
        """机器人当前所在的群。还没成功取过时返回 None，调用方继续显示本机记录。"""
        with self._thread_lock:
            if not self._joined_groups_ok:
                return None
            names = dict(self._joined_group_names)
            ids = list(self._joined_group_ids)
        return [(chat_id, names.get(chat_id, "")) for chat_id in ids]

    def refresh_current_groups(self) -> bool:
        """向飞书要一次当前所在的群。监听停着也可以要。失败时保留上一份。"""
        return self._refresh_joined_groups(self._require_lark_client(), stop_when_idle=False)

    def leave_groups(self, chat_ids: list[str]) -> list[str]:
        """让机器人退出这些群。名单里只有应用自己，不移出别人。"""
        wanted: list[str] = []
        for chat_id in chat_ids:
            chat_id = (chat_id or "").strip()
            if chat_id.startswith("oc_") and chat_id not in wanted:
                wanted.append(chat_id)
        if not wanted:
            return []
        if not (self.config.app_id or "").strip():
            raise RuntimeError("缺少飞书应用号，退不了群")
        client = self._require_lark_client()
        notes: list[str] = []
        changed = False
        for chat_id in wanted:
            with self._thread_lock:
                name = self._joined_group_names.get(chat_id, "")
            label = name or chat_id
            try:
                code, msg, invalid = self._leave_one(client, chat_id)
            except Exception as exc:
                notes.append(f"退出群失败 {label}: {public_feishu_text(exc)}")
                continue
            if code == 0 and invalid == 0:
                self._drop_joined_group(chat_id, suppress=True)
                self._close_group_topics(chat_id)
                self.clear_chat_memory(chat_id, "机器人退出群")
                changed = True
                notes.append(f"已退出群 {label}")
            else:
                notes.append(f"退出群失败 {label}: code={code} {public_feishu_text(msg)}")
        if changed:
            self._notify_sessions()
        return notes

    def _require_lark_client(self) -> Any:
        client = self._lark_client
        if client is not None:
            return client
        if not self.config.app_id or not self.config.app_secret:
            raise RuntimeError("飞书还没连上")
        import lark_oapi as lark

        client = (
            lark.Client.builder()
            .app_id(self.config.app_id)
            .app_secret(self.config.app_secret)
            .build()
        )
        self._lark_client = client
        return client

    def _leave_one(self, client: Any, chat_id: str) -> tuple[int, str, int]:
        from lark_oapi.api.im.v1 import DeleteChatMembersRequest, DeleteChatMembersRequestBody

        body = DeleteChatMembersRequestBody.builder().id_list([self.config.app_id]).build()
        request = (
            DeleteChatMembersRequest.builder()
            .chat_id(chat_id)
            .member_id_type("app_id")
            .request_body(body)
            .build()
        )
        response = call_feishu(self, lambda: client.im.v1.chat_members.delete(request))
        if response is None or not response.success():
            code = getattr(response, "code", "")
            msg = getattr(response, "msg", "")
            return int(code or -1), str(msg or ""), 1
        invalid = 0
        data = getattr(response, "data", None)
        if data is not None and getattr(data, "invalid_id_list", None):
            invalid = len(list(data.invalid_id_list))
        return int(getattr(response, "code", 0) or 0), str(getattr(response, "msg", "") or ""), invalid

    def _refresh_joined_groups(self, client: Any, *, stop_when_idle: bool = True) -> bool:
        """用机器人所在的群列表补上还没有会话的新群。失败时保留已经记下的群号和群名。"""
        with self._thread_lock:
            before = list(self._joined_group_ids)
            generation = self._left_generation
            write_generation = self._groups_write_generation
            join_tokens = dict(self._join_token)
        try:
            found, aborted = self._list_joined_groups(client, stop_when_idle=stop_when_idle)
        except Exception as exc:
            self._warn_listed_poll("_group_list_denied", "*", f"拉取所在群失败: {public_feishu_text(exc)}")
            return False
        if aborted:
            return False
        denied = getattr(self, "_group_list_denied", None)
        if isinstance(denied, set):
            denied.discard("*")
        with self._thread_lock:
            # 更新的一次列表已经写回时，这次旧结果不能覆盖它。
            if self._groups_write_generation != write_generation:
                return False
            if generation != self._left_generation:
                found = [(chat_id, name) for chat_id, name in found if chat_id not in self._left_ids]
            else:
                self._left_ids.clear()
            found_ids = [chat_id for chat_id, _name in found]
            arrived = [
                chat_id
                for chat_id in self._joined_group_ids
                if chat_id not in before and chat_id not in self._left_ids
            ]
            rejoined = [
                chat_id
                for chat_id in self._joined_group_ids
                if chat_id not in self._left_ids
                and self._join_token.get(chat_id) != join_tokens.get(chat_id)
            ]
            merged = list(found_ids)
            names = {chat_id: name for chat_id, name in found}
            for chat_id in [*arrived, *rejoined]:
                if chat_id not in merged:
                    merged.append(chat_id)
                    names.setdefault(chat_id, self._joined_group_names.get(chat_id, ""))
            names = {chat_id: names.get(chat_id, "") for chat_id in merged}
            self._groups_write_generation += 1
            changed = (
                not self._joined_groups_ok
                or merged != list(self._joined_group_ids)
                or names != self._joined_group_names
            )
            self._joined_group_ids = merged
            self._joined_group_names = names
            self._joined_groups_ok = True
            try:
                self.store.remember_group_names(names)
            except OSError as exc:
                self._emit(f"本地群名保存失败：{exc}")
        if changed:
            self._notify_sessions()
        self._close_left_group_topics(set(merged))
        return True

    def _list_joined_groups(self, client: Any, *, stop_when_idle: bool) -> tuple[list[tuple[str, str]], bool]:
        from lark_oapi.api.im.v1 import ListChatRequest

        found: list[tuple[str, str]] = []
        seen: set[str] = set()
        token = ""
        for _ in range(JOINED_GROUP_MAX_PAGES):
            if stop_when_idle and not self._running:
                return [], True
            builder = (
                ListChatRequest.builder()
                .page_size(JOINED_GROUP_PAGE_SIZE)
                .sort_type("ByActiveTimeDesc")
            )
            if token:
                builder = builder.page_token(token)
            request = builder.build()
            response = call_feishu(self, lambda req=request: client.im.v1.chat.list(req))
            if response is None or not response.success() or response.data is None:
                code = getattr(response, "code", "")
                msg = getattr(response, "msg", "")
                raise RuntimeError(f"code={code} msg={public_feishu_text(msg)}")
            data = response.data
            for item in getattr(data, "items", None) or []:
                chat_id = _joined_group_id(item)
                if not chat_id or chat_id in seen:
                    continue
                seen.add(chat_id)
                found.append((chat_id, str(getattr(item, "name", "") or "").strip()))
            if not getattr(data, "has_more", False):
                break
            token = str(getattr(data, "page_token", "") or "")
            if not token:
                return [], True
        else:
            return [], True
        return found, False

    def _known_group_chat_ids(self) -> list[str]:
        with self._thread_lock:
            if self._joined_groups_ok:
                return [chat_id for chat_id in self._joined_group_ids if self._group_allowed(chat_id)]
        chats: list[str] = []

        def add(chat_id: str) -> None:
            if self._group_allowed(chat_id) and chat_id not in chats:
                chats.append(chat_id)

        for item in self.store.list_sessions():
            if str(item.get("chat_type") or "") in {"", "p2p", "external"}:
                continue
            add(str(item.get("feishu_chat_id") or ""))
            add(str(item.get("chat_id") or ""))
        with self._thread_lock:
            metas = list(self._conv_meta.values())
            joined = list(self._joined_group_ids)
        for meta in metas:
            if str(meta.get("chat_type") or "") in {"", "p2p", "external"}:
                continue
            add(str(meta.get("chat_id") or ""))
        for chat_id in joined:
            add(chat_id)
        return chats

    def _poll_group_chat(self, client: Any, chat_id: str) -> None:
        covered = getattr(self, "_group_polled", None)
        if not isinstance(covered, dict):
            covered = {}
            self._group_polled = covered
        self._poll_listed_chat(
            client,
            chat_id,
            chat_type="group",
            covered_map=covered,
            denied_attr="_group_poll_denied",
            label="群聊",
        )

    def _poll_listed_chat(
        self,
        client: Any,
        chat_id: str,
        *,
        chat_type: str,
        covered_map: dict[str, int],
        denied_attr: str,
        label: str,
    ) -> None:
        from bridge.feishu.intake import LISTEN_CLOCK_SKEW_MS

        if not self._poll_allowed(chat_type, chat_id):
            return
        listen_after = self._accept_after_ms
        # 已读缓存一小时就过期。水位没推进过时停在开始监听，避免把更早的历史翻完。
        covered = covered_map.get(chat_id, 0)
        floor_ms = covered or (listen_after - LISTEN_CLOCK_SKEW_MS if listen_after else 0)
        # 单聊往回多看一会儿：根消息的话题号是有人回复之后才出现的，水位已经盖过它时也要能登记。
        if chat_type == "p2p" and covered:
            floor_ms = max(0, covered - THREAD_POLL_LOOKBACK_MS)
        try:
            items, reached = self._load_poll_pages(
                client,
                container_id_type="chat",
                container_id=chat_id,
                floor_ms=floor_ms,
            )
        except Exception as exc:
            self._warn_listed_poll(denied_attr, chat_id, f"{label}补拉失败 {chat_id}: {exc}")
            return
        denied = getattr(self, denied_attr, None)
        if isinstance(denied, set):
            denied.discard(chat_id)
        items = list(items)
        items.sort(key=lambda item: _coerce_ms(getattr(item, "create_time", None)) or 0)
        if chat_type == "p2p":
            self._learn_listed_peer(chat_id, items)
        newest = covered
        accepted = self._context_filter(chat_id)
        for item in items:
            if not self._running:
                return
            created = _coerce_ms(getattr(item, "create_time", None)) or 0
            if not accepted(item):
                newest = max(newest, created)
                continue
            sender = getattr(item, "sender", None)
            if self._own_listed_sender(sender):
                newest = max(newest, created)
                continue
            if chat_type == "p2p":
                self._register_p2p_thread_root(item, chat_id)
            if covered and created and created <= covered:
                newest = max(newest, created)
                continue
            message_id = str(getattr(item, "message_id", "") or "")
            if not message_id or self._already_seen(chat_id, message_id):
                newest = max(newest, created)
                continue
            if listen_after and created and created < listen_after - LISTEN_CLOCK_SKEW_MS:
                newest = max(newest, created)
                continue
            msg_type = str(getattr(item, "msg_type", "") or "")
            if msg_type and msg_type not in SUPPORTED_TYPES:
                newest = max(newest, created)
                continue
            body = getattr(item, "body", None)
            content = str(getattr(body, "content", "") or "{}")
            shim = self._topic_event(
                item,
                content=content,
                msg_type=msg_type or "text",
                feishu_chat=chat_id,
                chat_type=chat_type,
                thread_id=str(getattr(item, "thread_id", "") or ""),
            )
            self._on_message(shim)
            newest = max(newest, created)
        if reached and newest and self._running:
            covered_map[chat_id] = max(covered, newest)

    def _warn_listed_poll(self, denied_attr: str, chat_id: str, message: str) -> None:
        denied = getattr(self, denied_attr, None)
        if not isinstance(denied, set):
            denied = set()
            setattr(self, denied_attr, denied)
        if chat_id in denied:
            return
        denied.add(chat_id)
        self._emit(message)

    def _warn_topic_poll(
        self,
        thread_id: str,
        conv_id: str,
        message: str,
        *,
        missing_scope: bool = False,
    ) -> None:
        if not self._poll_warned:
            self._poll_warned = True
            self._emit(message + "。要记下话题里没 @ 的留言，需要开通并发布「获取群组中所有消息」（im:message.group_msg）。")
        if not missing_scope or thread_id in self._poll_denied_threads:
            return
        if str((self._conv_meta.get(conv_id) or {}).get("chat_type") or "") == "p2p":
            return
        self._poll_denied_threads.add(thread_id)
        self._notify_missing_group_scope(conv_id)

    def _notify_missing_group_scope(self, conv_id: str) -> None:
        if not str(conv_id).startswith("om_"):
            return
        text = (
            "这个话题里后面没 @ 的留言我收不到，也就记不下来。\n"
            "请给这个应用开通「获取群组中所有消息」（im:message.group_msg），创建版本并发布。\n"
            "发布后我能记下这些留言，但仍然要 @ 才会回复。没 @、也不在话题里的群消息仍然不会回复。"
        )
        try:
            response = self._reply_in_topic(conv_id, "post", post_body(text))
        except Exception as exc:
            self._emit(f"话题权限说明发送失败: {exc}")
            return
        if not response.success():
            self._emit(
                f"话题权限说明发送失败 code={response.code} msg={response.msg}"
            )

    def _own_listed_sender(self, sender: Any) -> bool:
        """识别补拉列表中机器人自己的消息，防止循环回复。"""
        sender_id = str(getattr(sender, "id", "") or "")
        if self._bot_open_id and sender_id == self._bot_open_id:
            return True
        sender_type = str(getattr(sender, "sender_type", "") or "")
        return sender_type in {"app", "bot"} and self._is_own_app_sender(sender)

    def _already_seen(self, feishu_chat_id: str, message_id: str) -> bool:
        if not message_id:
            return True
        with self._cache_lock:
            return message_id in (self._processed_messages.get(feishu_chat_id) or {})

    def _mark_seen(self, feishu_chat_id: str, message_id: str) -> None:
        if not feishu_chat_id or not message_id:
            return
        with self._cache_lock:
            self._processed_messages[feishu_chat_id][message_id] = time.time()

    def _topic_event(
        self,
        item: Any,
        *,
        content: str,
        msg_type: str,
        feishu_chat: str,
        chat_type: str,
        thread_id: str,
    ) -> Any:
        sender = getattr(item, "sender", None)
        message = type("EventMessage", (), {
            "message_id": getattr(item, "message_id", "") or "",
            "root_id": getattr(item, "root_id", "") or "",
            "parent_id": getattr(item, "parent_id", "") or "",
            "create_time": getattr(item, "create_time", None),
            "update_time": getattr(item, "update_time", None),
            "chat_id": feishu_chat,
            "thread_id": getattr(item, "thread_id", "") or thread_id,
            "chat_type": chat_type,
            "message_type": msg_type,
            "content": content,
            "mentions": getattr(item, "mentions", None) or [],
            "upper_message_id": getattr(item, "upper_message_id", None),
            "quote": getattr(item, "quote", None),
        })()
        sender_obj = type("EventSender", (), {
            "sender_type": getattr(sender, "sender_type", "") or "",
            "sender_name": getattr(getattr(sender, "sender_i18n_names", None), "zh_cn", "") or getattr(sender, "sender_name", ""),
            "sender_id": type("UserId", (), {"open_id": getattr(sender, "id", "") or ""})(),
        })()
        return type("EventData", (), {
            "event": type("Event", (), {"message": message, "sender": sender_obj})(),
        })()

    def _tracked_topic_roots(self) -> set[str]:
        roots = set(self._topic_roots)
        roots.update(item for item in self._active_convs if str(item).startswith("om_"))
        return roots

    def _is_tracked_topic_message(self, message: Any) -> bool:
        if str(getattr(message, "chat_type", "") or "") in {"", "p2p"}:
            return False
        return message_in_known_topic(
            message,
            known_threads=set(self._thread_conv),
            topic_roots=self._tracked_topic_roots(),
        )

    def _fill_interactive_message(self, message: Any) -> None:
        """当前这句是展不开的交互卡片时，解析前换成原始 JSON。"""
        client = getattr(self, "_lark_client", None)
        if client is None or message is None:
            return
        try:
            call_feishu(self, lambda: fill_interactive_content(
                client, message, self._emit, allow_message=self._context_filter(message.chat_id)
            ))
        except Exception as exc:
            self._emit(f"交互卡片补拉失败 {getattr(message, 'message_id', '')}: {exc}")

    def _remember_topic_aside(self, data: Any) -> None:
        """授权用户在话题里没有 @ 的话只记进这条话题，不回复。"""
        if not self._may_use(data):
            return
        conv_id = self._session_id(data)
        epoch = self._gen.get(conv_id, 0)
        with self.store.turn_scope(conv_id):
            self._record_topic_aside(data, conv_id, epoch)

    def _record_topic_aside(self, data, conv_id, epoch):
        message = data.event.message
        self._fill_interactive_message(message)
        parsed = None
        text = ""
        names = ""
        try:
            from bridge.feishu.mentions import (
                PEOPLE_PREFIX,
                fit_aside,
                mention_entries,
                names_line,
                remember_mentions,
                text_for_model,
            )

            parsed = parse_message(data)
            entries = mention_entries(message, included_ids=parsed.mention_ids if message.message_type == "post" else None)
            bot_open_id = getattr(self, "_bot_open_id", "") or ""
            remember_mentions(entries, bot_open_id)
            text = parsed.text if message.message_type == "post" else text_for_model(parsed.text or "", entries, bot_open_id)
            names = names_line(entries, bot_open_id).removeprefix(PEOPLE_PREFIX)
        except Exception:
            text = ""
        if not text:
            kind = str(getattr(message, "message_type", "") or "消息")
            text = f"[{kind}]"
        sender = message_sender_open_id(data)
        if not self.perms.can(sender, "use"):
            return
        with self._lane_lock, self.store.atomic():
            if self._gen.get(conv_id, 0) != epoch or self.store.is_stale(conv_id) or self._historical_reason(data):
                return
            self.store.upsert(
                conv_id,
                chat_type=str(getattr(message, "chat_type", "") or ""),
                feishu_chat_id=str(getattr(message, "chat_id", "") or ""),
                last_prompt=text[:200],
            )
            if (parsed is not None and message.message_type == "post" and message.message_id
                    and (parsed.attachments or "\n" in text or len(text) > 500)):
                refs = {}
                namespace = f"{conv_id}/{self.store.expected_generation(conv_id)}"
                detail = register_source(refs, namespace, message.message_id, "detail", message.message_id, "完整消息")
                self.store.save_history_refs(conv_id, refs)
                preview, _ = history_excerpt(text, 500)
                files = [a.name for a in parsed.attachments if a.kind in {"file", "media", "folder"}
                         and a.name and a.name not in preview and not (a.key and a.name.startswith(a.key))]
                labels = "、".join(name[:80] for name in files[:3])
                text = f"{preview} {labels} [完整消息 {detail}，可用 download_history_media 打开]".strip()
            line = fit_aside(sender, text, names)
            self.store.add_pending_aside(conv_id, line)
            recorded = text if not names else f"{text} || {names}"
            self.store.append_turn(conv_id, "user", f"（未@，只记录）{recorded}")
        self._notify_sessions()
        self._emit(
            f"话题内记下未@消息 conv={conv_id} message_id={getattr(message, 'message_id', '')}"
        )

    def _take_topic_aside(self, conv_id: str) -> str:
        # 等待下一次 @ 期间人员权限可能变化，按记录时保存的真实发送者再次核验。
        lines = [line for line in self.store.take_pending_aside(conv_id)
                 if self.perms.can(line.partition(": ")[0], "use")]
        if not lines:
            return ""
        # 记下取走的这几行。这一轮没交给模型时（停掉、失败、工作区无效）由收尾放回去。
        taken = getattr(self, "_taken_aside", None)
        if taken is None:
            taken = {}
            self._taken_aside = taken
        taken[conv_id] = list(lines)
        return (
            "【话题里你还没被@的对话，请知晓，不要单独回复这些】\n"
            + "\n".join(lines)
        )
