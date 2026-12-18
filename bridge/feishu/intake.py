from __future__ import annotations

import json
import random
import re
import threading
import time
from types import SimpleNamespace
from typing import Any

from bridge.feishu.ack_queue import begin_form_submit_log, defer_card_update
from bridge.feishu.api_call import call_feishu
from bridge.feishu.cards import later_card, later_notice, plan_done_card, waiting_card
from bridge.feishu.gate import TurnGate
from bridge.feishu.media.parse import message_sender_open_id, parse_message, take_raw_event
from bridge.feishu.rules import (
    CARD_CLICK_MISSED,
    STOP_BUTTON_RETIRED,
    _now_ms,
    bare_open_topic_request,
    is_new_chat_command,
    message_create_ms,
    message_in_known_topic,
    normalize_user_text,
    parse_command,
    topic_thread,
)
from bridge.config import backend_label
from bridge.permissions import denied_text

MESSAGE_CACHE_TIMEOUT = 3600
LIKE_REACTIONS = frozenset({"THUMBSUP", "DarkThumbsup", "PRAISE"})
HAPPY_REACTIONS = (
    "SMILE", "BLUSH", "JOYFUL", "APPLAUSE", "CLAP",
    "MUSCLE", "STRIVE", "SALUTE", "YEAH", "FISTBUMP",
)

# 指令要哪一项能力。没列在这里的（/状态、/帮助、/模型列表、/用量、/重载、/stop）不在这里拦。
_COMMAND_CAPS = {
    "new": "new_chat",
    "model": "set_model",
    "workspace": "bind_workspace",
}


# 本机时钟和飞书服务器可能差几秒。只放过开始监听前这一小段，更早的历史事件丢掉。
LISTEN_CLOCK_SKEW_MS = 15_000


def _control_input(parsed: Any) -> str:
    if parsed is None:
        return ""
    if parsed.control_text is not None:
        return parsed.control_text.strip().replace("／", "/")
    return normalize_user_text(parsed.text)


def mentions_everyone(message: Any) -> bool:
    """群里 @所有人 是广播，不交给 Cursor，也不回复。"""
    if getattr(message, "message_type", "") == "post":
        return "all" in getattr(message, "_post_mention_ids", ())
    if any(_is_all_mention(item) for item in getattr(message, "mentions", None) or []):
        return True
    content = str(getattr(message, "content", "") or "")
    compact = re.sub(r"\s+", "", content).lower()
    if "@_all" in compact:
        return True
    if '"user_id":"all"' in compact or '"userid":"all"' in compact:
        return True
    return False


def _is_all_mention(item: Any) -> bool:
    key = str(getattr(item, "key", "") or "").strip().lower()
    name = str(getattr(item, "name", "") or "").strip().lower()
    kind = str(getattr(item, "mentioned_type", "") or "").strip().lower()
    return key in {"@_all", "@all"} or kind == "all" or name in {"所有人", "all"}


def _mention_open_id(item: Any) -> str:
    ident = getattr(item, "id", None)
    if isinstance(ident, str):
        return ident.strip()
    if ident is None:
        return ""
    return str(getattr(ident, "open_id", "") or "").strip()


def _open_id_of(ident: Any) -> str:
    if isinstance(ident, str):
        return ident.strip()
    if isinstance(ident, dict):
        return str(ident.get("open_id") or "").strip()
    if ident is None:
        return ""
    return str(getattr(ident, "open_id", "") or "").strip()


def _raw_mentions(raw: Any) -> list[Any]:
    if not isinstance(raw, dict):
        return []
    event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    mentions = message.get("mentions")
    return list(mentions) if isinstance(mentions, list) else []


def _restore_post_mentions(data: Any) -> None:
    message = data.event.message
    mentions = list(getattr(message, "mentions", None) or [])
    for mention in mentions:
        if isinstance(getattr(mention, "id", None), dict):
            mention.id = _open_id_of(mention.id)
    for raw in _raw_mentions(getattr(data, "_raw_event", None)):
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or "")
        peer = _open_id_of(raw.get("id"))
        if any(getattr(m, "key", "") == key and _mention_open_id(m) == peer for m in mentions):
            continue
        mentions.append(SimpleNamespace(key=key, id=peer, name=raw.get("name") or "",
                                        mentioned_type=raw.get("mentioned_type") or ""))
    message.mentions = mentions
    message._post_mention_ids = tuple(parse_message(data).mention_ids)


def _content_mentions_open_id(message: Any, open_id: str) -> bool:
    """正文里的 at 标签。只认 user_id / open_id 写成这个机器人，避免把闲聊里的编号当成 @。"""
    if not open_id:
        return False
    content = str(getattr(message, "content", "") or "")
    pattern = re.compile(
        r"""\\?["']?(?:user_id|open_id)\\?["']?\s*[:=]\s*\\?["']"""
        + re.escape(open_id)
        + r"""\\?["']"""
    )
    return pattern.search(content) is not None


def _recover_unregistered_topic_bot_mention(
    message: Any,
    raw: Any,
    bot_open_id: str,
    *,
    known_threads: set[str],
    topic_roots: set[str],
) -> None:
    """开话题的第一句没 @。后面在话题里 @ 了机器人，但这句的 open_id 没解析出来。

    只补这一句，让它走原来的 mentions_bot 路径：登记话题并拉起对话。
    已经登记的话题、话题外的消息、没 @ 到这个机器人的，都不碰。
    """
    if str(getattr(message, "chat_type", "") or "") != "group":
        return
    if not topic_thread(message):
        return
    if message_in_known_topic(
        message,
        known_threads=known_threads,
        topic_roots=topic_roots,
    ):
        return
    bot_open_id = (bot_open_id or "").strip()
    if not bot_open_id or mentions_bot(message, bot_open_id):
        return
    from bridge.feishu.mentions import is_self_id

    mentioned = False
    for item in list(getattr(message, "mentions", None) or []) + _raw_mentions(raw):
        if isinstance(item, dict):
            key = str(item.get("key") or "").strip().lower()
            name = str(item.get("name") or "").strip().lower()
            if key in {"@_all", "@all"} or name in {"所有人", "all"}:
                continue
        elif _is_all_mention(item):
            continue
        ident = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
        if is_self_id(_open_id_of(ident), bot_open_id):
            mentioned = True
            break
    if not mentioned and _content_mentions_open_id(message, bot_open_id):
        mentioned = True
    if not mentioned:
        return
    current = list(getattr(message, "mentions", None) or [])
    current.append(type("Mention", (), {"key": "", "name": "", "id": bot_open_id, "mentioned_type": ""})())
    message.mentions = current


def mentions_bot(message: Any, bot_open_id: str = "") -> bool:
    """只认本应用的 open_id 或 app_id，身份不明时不把任意 @ 当作对机器人的请求。"""
    from bridge.feishu.mentions import is_self_id

    if getattr(message, "message_type", "") == "post":
        return any(peer != "all" and is_self_id(peer, bot_open_id)
                   for peer in getattr(message, "_post_mention_ids", ()))
    return any(not _is_all_mention(item) and is_self_id(_mention_open_id(item), bot_open_id)
               for item in getattr(message, "mentions", None) or [])


def should_accept_group_message(
    message: Any,
    bot_open_id: str = "",
    *,
    known_convs: set[str] | None = None,
    known_threads: set[str] | None = None,
    topic_roots: set[str] | None = None,
    reply_mode: str = "topic",
) -> bool:
    """单聊都收。已知话题里的消息没 @ 也收下，只记下来不回复。话题外只收 @ 机器人的。

    话题回复的群，每次 @ 都开成它自己的对话，所以已知话题按对话号认；群里直接回复时按单独开出的话题根认。
    """
    chat_type = str(getattr(message, "chat_type", "") or "")
    if chat_type == "p2p":
        return True
    if chat_type != "group":
        return False
    roots = topic_roots if (reply_mode or "topic").strip() == "group" else known_convs
    if message_in_known_topic(message, known_threads=known_threads, topic_roots=roots):
        return True
    return mentions_bot(message, bot_open_id)


def historical_reason(
    created_ms: int | None,
    *,
    listen_after_ms: int,
    chat_after_ms: int,
) -> str | None:
    """开始监听、开新对话之前的消息不回复。没有发送时间时无法判断，仍交给后面处理。"""
    if created_ms is None or (listen_after_ms <= 0 and chat_after_ms <= 0):
        return None
    if chat_after_ms and created_ms < chat_after_ms:
        return "早于本对话新开时间"
    if listen_after_ms and created_ms < listen_after_ms - LISTEN_CLOCK_SKEW_MS:
        return "早于本次开始监听"
    return None


def _repeat_accepted_form(gate: TurnGate, message_id: str) -> bool:
    """这张填写卡已经收下。再点一次提交不是新的一次选择。"""
    if str(gate.public_result().get("outcome") or "") != "answered":
        return False
    if not message_id:
        return False
    return any(form.message_id == message_id for form in gate.submitted_forms)


def _form_value(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if isinstance(raw, dict):
        return raw
    return None


class IntakeMixin:
    def _group_allowed(self, chat_id: str) -> bool:
        allowed = getattr(self.config, "allowed_chat_ids", None)
        return bool(chat_id and chat_id.startswith("oc_") and isinstance(allowed, (list, tuple, set))
                    and chat_id in allowed)

    def _direct_chat_allowed(self, chat_id: str) -> bool:
        # 历史轮询没有当前发送者。只查询已知且仍有使用权限的单聊。
        if not chat_id or not chat_id.startswith("oc_"):
            return False
        peer = self.store.get_chat_peer(chat_id)
        return bool(peer and self.perms.can(peer, "use"))

    def _known_chat_allowed(self, chat_id: str) -> bool:
        return self._group_allowed(chat_id) or self._direct_chat_allowed(chat_id)

    def _poll_allowed(self, chat_type: str, chat_id: str) -> bool:
        if chat_type == "p2p":
            return self._direct_chat_allowed(chat_id)
        return chat_type == "group" and self._group_allowed(chat_id)

    def _context_filter(self, chat_id: str):
        """从飞书补读消息时，先核对原会话和真实作者，再解析正文、引用或附件。"""
        def allowed(item: Any) -> bool:
            if not chat_id or getattr(item, "chat_id", None) != chat_id or getattr(item, "deleted", False):
                return False
            sender = getattr(item, "sender", None)
            if getattr(sender, "sender_type", "") in {"app", "bot"}:
                return self._is_own_app_sender(sender)
            peer = str(getattr(sender, "id", "") or "")
            return bool(getattr(sender, "sender_type", "") == "user" and peer and self.perms.can(peer, "use"))
        return allowed

    def _on_reaction_created(self, data: Any) -> None:
        event = getattr(data, "event", None)
        reaction = getattr(event, "reaction_type", None)
        message_id = str(getattr(event, "message_id", "") or "")
        if (
            not self._want_running
            or getattr(event, "operator_type", "") != "user"
            or not self.perms.can(_open_id_of(getattr(event, "user_id", None)), "use")
            or getattr(reaction, "emoji_type", "") not in LIKE_REACTIONS
            or not message_id.startswith("om_")
        ):
            return
        self._emit(f"收到点赞 message_id={message_id} emoji={reaction.emoji_type}")
        action_time = getattr(event, "action_time", None)
        if action_time:
            try:
                if int(action_time) < self._accept_after_ms - LISTEN_CLOCK_SKEW_MS:
                    return
            except (TypeError, ValueError):
                return
        executor = self._executor
        if executor is None:
            return
        now = time.time()
        with self._cache_lock:
            expired = [mid for mid, stamp in self._happy_reactions.items() if now - stamp > MESSAGE_CACHE_TIMEOUT]
            for mid in expired:
                del self._happy_reactions[mid]
            if message_id in self._happy_reactions:
                return
            self._happy_reactions[message_id] = now
        try:
            executor.submit(self._respond_to_like, message_id)
        except RuntimeError:
            with self._cache_lock:
                self._happy_reactions.pop(message_id, None)

    def _respond_to_like(self, message_id: str) -> None:
        from lark_oapi.api.im.v1 import GetMessageRequest

        responded = False
        try:
            client = self._lark_client
            if not self._want_running or client is None:
                return
            request = GetMessageRequest.builder().message_id(message_id).build()
            response = call_feishu(self, lambda: client.im.v1.message.get(request))
            if not response.success():
                self._emit(f"读取被点赞消息失败 code={response.code} msg={response.msg}")
                return
            for message in getattr(response.data, "items", None) or []:
                if message.message_id != message_id or not self._is_own_app_sender(message.sender):
                    continue
                if self._want_running and self._known_chat_allowed(getattr(message, "chat_id", "")):
                    responded = self._react_to_message(message_id, random.choice(HAPPY_REACTIONS))
                    if responded:
                        self._emit(f"已回应点赞 message_id={message_id}")
                break
        except Exception as exc:
            self._emit(f"回应点赞失败: {exc}")
        finally:
            if not responded:
                with self._cache_lock:
                    self._happy_reactions.pop(message_id, None)

    def _forget_message(self, chat_id: str, message_id: str) -> None:
        """没能交出去的消息从已读缓存拿掉，话题轮询还能再收一次。"""
        if not chat_id or not message_id:
            return
        with self._cache_lock:
            chat_messages = self._processed_messages.get(chat_id)
            if chat_messages:
                chat_messages.pop(message_id, None)

    def _on_message(self, data: Any) -> None:
        # 长连接重连时 _running 会短暂为假，但还想接着听。这时不能把已经推过来的消息丢掉。
        # 单聊主对话靠自己的补拉，已经开出的话题靠话题轮询。重连空档里仍收下，真正停止才不收。
        if not self._want_running:
            return
        raw_event = take_raw_event()
        if raw_event is not None:
            data._raw_event = raw_event
        # 在写入消息缓存、话题和单聊状态、解析附件或处理指令之前先检查来源。
        if not self._may_use(data):
            return
        message = data.event.message
        sender = data.event.sender
        message_id = getattr(message, "message_id", "")
        if not message_id:
            return
        chat_id = message.chat_id

        now = time.time()
        with self._cache_lock:
            chat_messages = self._processed_messages[chat_id]
            expired = [
                key
                for key, ts in chat_messages.items()
                if now - ts > MESSAGE_CACHE_TIMEOUT
            ]
            for key in expired:
                del chat_messages[key]
            if message_id in chat_messages:
                self._emit(f"忽略重复消息 {message_id}")
                return
            chat_messages[message_id] = now

        is_post = getattr(message, "message_type", "") == "post"
        if getattr(data, "_received_mono", None) is None:
            setattr(data, "_received_mono", time.monotonic())
        if message.chat_type == "p2p":
            self._observe_direct_peer(chat_id, message_sender_open_id(data), message_id=message_id,
                                      name=getattr(sender, "sender_name", "") or "")
        if is_post:
            _restore_post_mentions(data)
        if mentions_everyone(message):
            if self._is_tracked_topic_message(message):
                self._stamp_conversation(data)
                if not self._reject_historical(data):
                    self._remember_topic_aside(data)
            else:
                self._emit(f"忽略@所有人消息 message_id={message_id}")
            return
        reply_mode = self._message_reply_mode(message)
        known_roots = (
            set(self._topic_roots)
            if (reply_mode or "topic").strip() == "group"
            else set(self._active_convs)
        )
        if not is_post:
            _recover_unregistered_topic_bot_mention(
                message,
                getattr(data, "_raw_event", None),
                getattr(self, "_bot_open_id", "") or "",
                known_threads=set(self._thread_conv),
                topic_roots=known_roots,
            )
        if not should_accept_group_message(
            message,
            self._bot_open_id,
            known_convs=set(self._active_convs),
            known_threads=set(self._thread_conv),
            topic_roots=set(self._topic_roots),
            reply_mode=reply_mode,
        ):
            if reply_mode == "group":
                self._emit(
                    f"忽略群回复模式下没@机器人的消息 {message_id} "
                    f"thread={getattr(message, 'thread_id', None) or '-'} "
                    f"root={getattr(message, 'root_id', None) or '-'}"
                )
            else:
                self._emit(
                    f"忽略群里没@机器人、也不在当前话题里的消息 {message_id} "
                    f"thread={getattr(message, 'thread_id', None) or '-'} "
                    f"root={getattr(message, 'root_id', None) or '-'}"
                )
            return
        self._stamp_conversation(data)
        if self._reject_historical(data):
            return
        # 到达时表还开着就记下。后面点了提交再处理这条消息，也不能改时间线或把完成态改成已停止。
        arrived_during_ask = self._ask_form_open(self._session_id(data), data)
        setattr(data, "_ask_open_at_arrival", arrived_during_ask)
        if not arrived_during_ask:
            self._arm_new_chat_cutoff(data)
        if self._reject_historical(data):
            self._restore_new_chat_cutoff(data)
            return
        if self._is_tracked_topic_message(message) and not mentions_bot(message, self._bot_open_id):
            self._restore_new_chat_cutoff(data)
            self._remember_topic_aside(data)
            return
        self._emit(f"收到消息 chat_id={chat_id} message_id={message_id}")
        executor = self._executor
        if executor is None:
            self._restore_new_chat_cutoff(data)
            self._forget_message(chat_id, message_id)
            self._emit(f"监听已停止，丢弃消息 {message_id}")
            return
        try:
            executor.submit(self._ingest, data)
        except RuntimeError:
            self._restore_new_chat_cutoff(data)
            self._forget_message(chat_id, message_id)
            self._emit(f"监听已停止，丢弃消息 {message_id}")

    def _may_use(self, data: Any) -> bool:
        """只接受授权用户的单聊和明确允许的群。未知来源不触发操作。"""
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        chat_id = str(getattr(message, "chat_id", "") or "")
        chat_type = getattr(message, "chat_type", "")
        if (not chat_id.startswith("oc_") or getattr(getattr(event, "sender", None), "sender_type", "") != "user"
                or (chat_type != "p2p" and not (chat_type == "group" and self._group_allowed(chat_id)))):
            return False
        sender = message_sender_open_id(data)
        if not sender.startswith("ou_"):
            return False
        if self.perms.can(sender, "use"):
            return True
        message_id = str(getattr(message, "message_id", "") or "")
        self._emit(f"忽略没有使用权限的人 open_id={sender or '未知'} message_id={message_id}")
        if sender:
            self.denied_senders[sender] = {
                "chat_id": str(getattr(message, "chat_id", "") or ""),
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            while len(self.denied_senders) > 50:
                self.denied_senders.pop(next(iter(self.denied_senders)))
        return False

    def _lacks(self, data: Any, cap: str) -> bool:
        """发送者没有这项能力时回一句并返回 True。"""
        if self.perms.can(message_sender_open_id(data), cap):
            return False
        self._reply(data, denied_text(cap))
        return True

    def _may_stop(self, data: Any, chat_id: str) -> bool:
        """自己发起的一轮随时能停。停别人的要有「停止别人的一轮」。没有在跑的一轮时不拦，照常回没有进行中。"""
        sender = message_sender_open_id(data)
        gate = self._current_gate(chat_id)
        starter = str(getattr(gate, "sender_open_id", "") or "") if gate is not None else ""
        if not starter or starter == sender or self.perms.can(sender, "stop_others"):
            return True
        self._reply(data, denied_text("stop_others"))
        return False

    def _queued_by_others(self, data: Any, chat_id: str) -> bool:
        """这条对话里还排着的留言有没有别人发的。/stopall 会把它们一起丢掉，要有「停止别人的一轮」。"""
        sender = message_sender_open_id(data)
        with self._lane_lock:
            jobs = list(self._queues.get(chat_id) or [])
        for job in jobs:
            try:
                other = message_sender_open_id(job["data"])
            except Exception:
                other = ""
            if other and other != sender:
                return True
        return False

    def _ack(self, content: str, *, kind: str = "info", card: dict[str, Any] | None = None) -> Any:
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

        body: dict[str, Any] = {"toast": {"type": kind, "content": content}}
        if card is not None:
            body["card"] = {"type": "raw", "data": card}
        return P2CardActionTriggerResponse(body)

    def _defer_card(self, work) -> None:
        """改卡片等回执写上长连接并静默一会儿再发。这次点击没有排上队时，直接另开线程。"""
        if defer_card_update(work):
            return
        threading.Thread(target=work, name="card_ack", daemon=True).start()

    def _on_card(self, data: Any) -> Any:
        saved = {"ok": False}
        try:
            return self._handle_card_click(data, saved)
        except Exception as exc:
            self._emit(f"卡片点击处理失败: {exc}")
            if saved["ok"]:
                return self._ack("已收到")
            return self._ack(CARD_CLICK_MISSED)

    def _handle_card_click(self, data: Any, saved: dict[str, bool]) -> Any:
        action = getattr(getattr(data, "event", None), "action", None)
        raw_value = getattr(action, "value", None)
        if isinstance(raw_value, str):
            try:
                raw_value = json.loads(raw_value)
            except json.JSONDecodeError:
                raw_value = {}
        value = dict(raw_value or {})
        if str(value.get("k") or "") == "stop":
            # 改造前发出的进度卡片上还有停止按钮。停止只走 /stop，这里不再取消这一轮。
            return self._ack(STOP_BUTTON_RETIRED)
        token = str(value.get("t") or "")
        message_id = str(
            getattr(getattr(getattr(data, "event", None), "context", None), "open_message_id", "") or ""
        )
        gate = self._gate_for_token(token) or self._gate_for_ask_message(message_id)
        kind_hint = str(value.get("k") or "")
        if gate is not None and message_id:
            current_card = ""
            if kind_hint == "ask":
                current_card = gate.ask_message_id
            elif kind_hint == "plan":
                current_card = gate.plan_message_id
            if current_card and message_id != current_card:
                return self._ack("这张卡片上的一轮已经结束")
        form_value = _form_value(getattr(action, "form_value", None))
        actor = str(getattr(getattr(data.event, "operator", None), "open_id", "") or "")
        callback_chat = str(getattr(getattr(data.event, "context", None), "open_chat_id", "") or "")
        if (not self._want_running or gate is None or not actor or actor != gate.sender_open_id
                or not self.perms.can(actor, "use")
                or (callback_chat and callback_chat != gate.feishu_chat_id)
                or (gate.chat_type != "p2p" and not self._poll_allowed(gate.chat_type, gate.feishu_chat_id))):
            return self._ack("只有本轮发起人可以在原会话中确认")
        if form_value:
            accepted = gate.submit_form(form_value, message_id, actor)
            self._emit(f"表单提交 accepted={accepted} keys={list(form_value)}")
            if not accepted:
                if gate.pending() and not gate.is_claimed():
                    return self._ack("请先填写，再点提交")
                if _repeat_accepted_form(gate, message_id):
                    begin_form_submit_log(message_id, will_patch=False)
                    return self._ack("已提交", kind="success")
                return self._ack("这轮选择已经结束")
            saved["ok"] = True
            # 等待态放进这次回执。不再紧跟着用更新接口改同一张卡，避免和回执叠在一起。
            form = gate.take_card_update()
            begin_form_submit_log(message_id, will_patch=False)
            shown = waiting_card(form.spec, form.result) if form is not None else None
            return self._ack("已提交", kind="success", card=shown)
        click_chat = gate.chat_id if gate is not None else ""
        epoch, progress_open = self._card_progress_open(click_chat)
        accepted = bool(gate and token and gate.submit_action(value, actor))
        if accepted:
            saved["ok"] = True
        self._emit(f"卡片点击 accepted={accepted} kind={kind_hint}")
        kind = str(value.get("k") or "")
        if str(value.get("o") or "") == "later" and kind == "ask":
            spec: dict[str, Any] = {}
            if gate is not None:
                spec, _picks, _open = gate.ask_state()
                if not accepted and str(gate.public_result().get("outcome") or "") != "later":
                    return self._ack("这轮选择已经结束")
            target = message_id or (gate.ask_message_id if gate is not None else "")
            chat_id = gate.chat_id if gate is not None else ""
            chat_type = gate.chat_type if gate is not None else ""
            notice = later_notice(chat_type)

            def publish_later(epoch: int = epoch, progress_open: bool = progress_open) -> None:
                try:
                    card = later_card(spec, chat_type)
                    if target:
                        self._patch_card(target, card)
                except Exception as exc:
                    self._emit(f"更新暂缓卡片失败: {exc}")
                if accepted and chat_id and progress_open:
                    self._mark_status(chat_id, notice, running=True, epoch=epoch)

            self._defer_card(publish_later)
            return self._ack("已暂缓")
        if kind == "plan":
            outcome = "accepted" if str(value.get("o") or "") == "accept" else "rejected"
            reason = "" if outcome == "accepted" else "用户选择先不改"
            spec: dict[str, Any] = {}
            if gate is not None and (accepted or gate.token == token):
                spec, _picks, _open = gate.ask_state()
                result = gate.public_result()
                if str(result.get("outcome") or "") in {"accepted", "rejected"}:
                    outcome = str(result.get("outcome") or outcome)
                    reason = str(result.get("reason") or reason)
            target = message_id or (gate.plan_message_id if gate is not None else "")
            label = "接受" if outcome == "accepted" else "先不改"
            chat_id = gate.chat_id if accepted and gate is not None else ""

            def publish_plan(epoch: int = epoch, progress_open: bool = progress_open) -> None:
                try:
                    card = plan_done_card(spec, outcome, reason)
                    if target:
                        self._patch_card(target, card)
                except Exception as exc:
                    self._emit(f"更新计划卡片失败: {exc}")
                if chat_id and progress_open:
                    self._mark_status(chat_id, f"已选择{label}，正在继续。", running=True, epoch=epoch)

            self._defer_card(publish_plan)
            return self._ack(f"已选择{label}", kind="success")
        if accepted and gate is not None and kind == "ask":
            chat_id = gate.chat_id
            if progress_open:
                self._defer_card(
                    lambda chat_id=chat_id, epoch=epoch: self._mark_status(
                        chat_id,
                        "已记下。请点卡片上的「提交」。",
                        running=True,
                        epoch=epoch,
                    )
                )
            return self._ack("已记下。点「提交」。")
        if accepted and gate is not None and gate.pending():
            toast_text = "请继续选择"
            chat_id = gate.chat_id
            if progress_open:
                self._defer_card(
                    lambda chat_id=chat_id, epoch=epoch: self._mark_status(
                        chat_id, "已记下这个选项，请继续选剩下的。", running=True, epoch=epoch
                    )
                )
        elif accepted and gate is not None:
            picked = str(value.get("n") or value.get("o") or "")
            note = "已收到选择，正在继续。" if not picked else f"已选择 {picked}，正在继续。"
            toast_text = "已收到，正在继续"
            chat_id = gate.chat_id
            if progress_open:
                self._defer_card(
                    lambda chat_id=chat_id, epoch=epoch, note=note: self._mark_status(
                        chat_id, note, running=True, epoch=epoch
                    )
                )
        else:
            toast_text = "这轮选择已经结束"
        return self._ack(toast_text)

    def _gate_for_token(self, token: str) -> TurnGate | None:
        if not token:
            return None
        with self._gate_lock:
            for gate in self._gates.values():
                if gate.token == token:
                    return gate
        return None

    def _gate_for_ask_message(self, message_id: str) -> TurnGate | None:
        if not message_id:
            return None
        with self._gate_lock:
            for gate in self._gates.values():
                if gate.ask_message_id == message_id and gate.pending():
                    return gate
        return None

    def _pending_gate(self, chat_id: str, data: Any) -> TurnGate | None:
        """这条对话在等的表单。别处只按话题号认，话题外引用话题根的消息不去接那个话题的表单。"""
        gate = self._current_gate(chat_id)
        if gate is not None and gate.pending():
            return gate
        message = getattr(getattr(data, "event", None), "message", None)
        thread_id = str(getattr(message, "thread_id", "") or "")
        if not thread_id:
            return None
        with self._gate_lock:
            for item in self._gates.values():
                if item.pending() and thread_id == item.thread_id:
                    return item
        return None

    def _ask_form_open(self, chat_id: str, data: Any) -> bool:
        """正在等一张填写卡。计划确认卡、发不出去后的文字都不算。不用残留的卡片 id。"""
        gate = self._pending_gate(chat_id, data)
        if gate is None or not gate.pending():
            return False
        _spec, _picks, still_open = gate.ask_state()
        return still_open and gate.ask_is_card

    def _ask_blocks_text(self, chat_id: str, data: Any) -> bool:
        """填写卡还开着就挡住。到达时占着卡、随后改成文字的，改由打字交表。"""
        if self._ask_form_open(chat_id, data):
            return True
        if not getattr(data, "_ask_open_at_arrival", False):
            return False
        gate = self._pending_gate(chat_id, data)
        if gate is None or not gate.pending():
            return True
        _spec, _picks, still_open = gate.ask_state()
        if still_open and not gate.ask_is_card:
            return False
        return True

    def _ingest(self, data: Any) -> None:
        # 长连接重连时 _running 会短暂为假。消息在 _on_message 里已经标成已读，
        # 这里再丢掉的话飞书不会重推，单聊补拉也会当成处理过。真正停止才放弃。
        if not self._want_running:
            message = getattr(getattr(data, "event", None), "message", None)
            if message is not None:
                self._forget_message(
                    str(getattr(message, "chat_id", "") or ""),
                    str(getattr(message, "message_id", "") or ""),
                )
            self._restore_new_chat_cutoff(data)
            return
        if not self._may_use(data):
            self._restore_new_chat_cutoff(data)
            return
        message = data.event.message
        self._fill_interactive_message(message)
        chat_id = self._session_id(data)
        try:
            parsed = parse_message(data)
        except ValueError:
            parsed = None
        text = _control_input(parsed)
        command = parse_command(
            text,
            is_new_chat=lambda raw: is_new_chat_command(raw, self.config.new_chat_command),
        )
        gate = self._pending_gate(chat_id, data)
        ask_open = self._ask_blocks_text(chat_id, data)
        # 填写表只认卡片上的「提交」。@、打字、新对话都不交表，也不改这张卡。
        # 指令在模型开口之前就生效，权限也在这里拦。没有权限就回一句，这条不再往下走。
        if command:
            needed = _COMMAND_CAPS.get(command[0], "")
            # /工作区 不带目标只是查看，不用权限。
            if command[0] == "workspace" and not command[1].strip():
                needed = ""
            if needed and self._lacks(data, needed):
                if command[0] == "new":
                    self._restore_new_chat_cutoff(data)
                return
        if command and command[0] == "new" and not ask_open:
            try:
                self._begin_new_chat(data)
            except Exception:
                self._restore_new_chat_cutoff(data)
                raise
            self._restore_new_chat_cutoff(data, revert=False)
            return
        if command and command[0] == "new":
            self._restore_new_chat_cutoff(data)
        # 卡片上没有停止按钮了。填写表开着时 /stop 也要能停，否则这一轮只能等到表单超时。
        if command and command[0] in {"stop", "stopall"}:
            if self._may_stop(data, chat_id):
                if command[0] == "stopall":
                    if self._queued_by_others(data, chat_id) and self._lacks(data, "stop_others"):
                        return
                    self._stop_all(data, chat_id)
                else:
                    self._stop_current(data, chat_id)
            return
        if command and command[0] == "workspace":
            self._handle_workspace_command(data, chat_id, command[1])
            return
        # 只有命令词的先答，免得被正在等的表单当成回答；带正文的命令等表单判断完再处理。
        bare = bool(command) and not command[1] and not (parsed and parsed.attachments)
        if bare and self._handle_command(data, chat_id, command[0], command[1], parsed):
            return
        answer = text
        if parsed and parsed.control_text is not None and not parsed.attachments:
            answer = text or parsed.text.strip()
        if gate is not None and gate.pending() and answer and not ask_open:
            sender = data.event.sender
            actor = message_sender_open_id(data) if getattr(sender, "sender_type", "") == "user" else ""
            if actor != gate.sender_open_id or message.chat_id != gate.feishu_chat_id:
                self._reply(data, "只有本轮发起人可以在原会话中确认。")
                return
            status = gate.submit_text(answer, actor)
            if status == "hold":
                self._reply(
                    data,
                    "这次填写还开着。请在卡片里填完后点「提交」。只发「提交」不会另开一轮。",
                )
                return
            if status == "dup":
                return
            if status == "done":
                spec, _picks, _open = gate.ask_state()
                result = gate.public_result()
                outcome = str(result.get("outcome") or "")
                form = gate.take_card_update()
                if gate.plan_message_id and outcome in {"accepted", "rejected"}:
                    try:
                        self._patch_card(
                            gate.plan_message_id,
                            plan_done_card(spec, outcome, str(result.get("reason") or "")),
                        )
                    except Exception as exc:
                        self._emit(f"更新计划卡片失败: {exc}")
                elif form is not None:
                    self._show_waiting_form(form)
                self._mark_status(chat_id, "已收到你的回复，正在继续。", running=True)
                label = backend_label(
                    self.store.get_chat_agent(str(message.chat_id or ""))["backend"] or self.config.default_backend
                )
                self._reply(data, f"已收到你的回复，{label} 会接着处理。")
                return
        if command and not bare and self._handle_command(data, chat_id, command[0], command[1], parsed):
            return
        if (
            bare_open_topic_request(text)
            and not ask_open
            and not (gate is not None and gate.pending())
            and self._take_bare_open_topic(data, chat_id, text)
        ):
            return
        override = command[1] if command else None
        self._enqueue(chat_id, data, prompt_override=override)

    def _historical_reason(self, data: Any) -> str | None:
        message = data.event.message
        chat_id = self._session_id(data)
        return historical_reason(
            message_create_ms(message, getattr(data, "_raw_event", None)),
            listen_after_ms=self._accept_after_ms,
            chat_after_ms=self._chat_accept_after.get(chat_id, 0),
        )

    def _reject_historical(self, data: Any) -> bool:
        reason = self._historical_reason(data)
        if not reason:
            return False
        message = data.event.message
        created = message_create_ms(message, getattr(data, "_raw_event", None))
        age = ""
        if created:
            age = f"，约 {max(0, _now_ms() - created) / 1000:.0f}s 前"
        message_id = getattr(message, "message_id", "") or ""
        self._emit(f"忽略历史消息 {message_id}（{reason}{age}）")
        return True

    def _arm_new_chat_cutoff(self, data: Any) -> None:
        """先记下新对话起点，避免这条指令还在排队时，更早的历史消息先被回复。"""
        message = data.event.message
        if (message.message_type or "") not in {"text", "post"}:
            return
        try:
            parsed = parse_message(data)
        except ValueError:
            return
        if not is_new_chat_command(_control_input(parsed), self.config.new_chat_command):
            return
        chat_id = self._session_id(data)
        mark = message_create_ms(message, getattr(data, "_raw_event", None)) or _now_ms()
        prev = self._chat_accept_after.get(chat_id, 0)
        setattr(data, "_new_chat_expected_seq", self.store.current_seq(chat_id))
        setattr(data, "_new_chat_cutoff_mark", mark)
        if mark > prev:
            self._new_chat_cutoff_stack(chat_id).append((mark, prev))
            self._chat_accept_after[chat_id] = mark
            setattr(data, "_new_chat_cutoff_armed", True)
        self._emit(f"新对话起点 chat_id={chat_id}，只回复这条之后的消息")

    def _new_chat_cutoff_stack(self, chat_id: str) -> list[tuple[int, int]]:
        stacks = getattr(self, "_new_chat_cutoff_stacks", None)
        if stacks is None:
            stacks = {}
            self._new_chat_cutoff_stacks = stacks
        return stacks.setdefault(chat_id, [])

    def _restore_new_chat_cutoff(self, data: Any, *, revert: bool = True) -> None:
        """没执行的新对话按自己的上一个起点撤回。已经执行的只从栈里拿掉，起点留着。"""
        if not getattr(data, "_new_chat_cutoff_armed", False):
            return
        setattr(data, "_new_chat_cutoff_armed", False)
        chat_id = self._session_id(data)
        mark = int(getattr(data, "_new_chat_cutoff_mark", 0) or 0)
        stack = self._new_chat_cutoff_stack(chat_id)
        index = next((i for i, item in enumerate(stack) if item[0] == mark), None)
        if index is None:
            return
        removed_prev = stack[index][1]
        del stack[index]
        if revert:
            for later in range(index, len(stack)):
                later_mark, later_prev = stack[later]
                if later_prev == mark:
                    stack[later] = (later_mark, removed_prev)
            if self._chat_accept_after.get(chat_id, 0) == mark:
                if removed_prev:
                    self._chat_accept_after[chat_id] = removed_prev
                else:
                    self._chat_accept_after.pop(chat_id, None)
        if not stack:
            stacks = getattr(self, "_new_chat_cutoff_stacks", None)
            if stacks is not None:
                stacks.pop(chat_id, None)
