"""仅记录已授权单聊用户与会话的关联。姓名只取飞书返回的身份字段。"""
from __future__ import annotations

import time

from bridge.feishu.api_call import call_feishu
from bridge.feishu.mentions import MentionEntry, is_bot_id, known_display_names, remember_mentions


def _person_in_message(item, chat, peer):
    if getattr(item, "deleted", False) or getattr(item, "chat_id", "") != chat:
        return "", ""
    sender = getattr(item, "sender", None)
    who = getattr(sender, "id", "") or ""
    if getattr(sender, "sender_type", "") != "user" or not who.startswith("ou_") or (peer and peer != who):
        return "", ""
    name = getattr(getattr(sender, "sender_i18n_names", None), "zh_cn", "") or getattr(sender, "sender_name", "")
    return who, (name or "").strip()


class DirectPeersMixin:
    def _on_p2p_entered(self, data):
        if self._want_running:
            event = data.event
            self._observe_direct_peer(event.chat_id, getattr(event.operator_id, "open_id", ""))

    def _restore_direct_people(self):
        chats = self.store.known_direct_chats()
        for chat, peer in chats.items():
            if not self._want_running:
                return
            if peer:
                self._observe_direct_peer(chat, peer, replace_peer=False)
        # 手工登记过、还没有单聊记录的人也可以用通讯录姓名。
        peers = set(chats.values())
        names = known_display_names()
        client = self._lark_client
        for peer, user in self.perms.users().items():
            if not self._want_running or client is not self._lark_client or client is None:
                return
            if (peer not in peers and peer not in names and not user["name"]
                    and peer.startswith("ou_") and self.perms.can(peer, "use")):
                name = self._contact_name(client, peer)
                if name and self._want_running and client is self._lark_client and self._remember_peer_name(peer, name, only_missing=True):
                    self._on_people_changed()

    def _learn_listed_peer(self, chat, items):
        # 补拉常常遇到长连接已交付的消息。即使消息去重，也可采用飞书新返回的姓名。
        peer = self.store.get_chat_peer(chat)
        for item in reversed(items):
            who, name = _person_in_message(item, chat, peer)
            if not who or not name or name in {who, "未命名"}:
                continue
            if self._listed_peer_names.get(chat) != (who, name) and self._observe_direct_peer(chat, who, name=name, replace_peer=False):
                self._listed_peer_names[chat] = (who, name)
            return

    def _observe_direct_peer(self, chat, peer, *, message_id="", name="", lookup=True, replace_peer=True):
        if not (chat or "").startswith("oc_") or not (peer or "").startswith("ou_") or peer == self._bot_open_id or is_bot_id(peer):
            return False
        if not self.perms.can(peer, "use"):
            return False
        try:
            changed = self.store.set_chat_peer(chat, peer, replace=replace_peer)
            if changed is None:
                return False
            named = self._remember_peer_name(peer, name, only_missing=not lookup)
            if changed or named:
                self._on_people_changed()
            if lookup and (not name or name in {peer, "未命名"}):
                self._queue_direct_name(chat, peer, message_id)
            return True
        except OSError as exc:
            self._emit(f"保存单聊对象失败：{exc}")
            return False

    @staticmethod
    def _remember_peer_name(peer, name, *, only_missing=False):
        if not name or name in {peer, "未命名"}:
            return False
        return remember_mentions([MentionEntry("", name, peer, False)], only_missing=only_missing)

    def _queue_direct_name(self, chat, peer, message_id):
        # 首条消息和进入空会话分开重试，进入时查不到姓名不妨碍首条消息补齐。
        executor = self._people_executor
        client = self._lark_client
        if executor is None or client is None or not chat.startswith("oc_"):
            return
        key = (chat, bool(message_id))
        now = time.monotonic()
        with self._cache_lock:
            if now < self._direct_name_due.get(key, 0):
                return
            self._direct_name_due[key] = now + 300
        if peer and known_display_names().get(peer):
            return
        try:
            executor.submit(self._fetch_direct_name, client, chat, peer, message_id)
        except RuntimeError:
            pass  # 停止监听时线程池可能正好关闭，下次启动会补齐。

    def _contact_name(self, client, peer):
        from lark_oapi.api.contact.v3 import GetUserRequest

        try:
            req = GetUserRequest.builder().user_id(peer).user_id_type("open_id").build()
            reply = call_feishu(self, lambda: client.contact.v3.user.get(req))
            if reply.success():
                user = getattr(reply.data, "user", None)
                return (getattr(user, "name", "") or getattr(user, "en_name", "") or "").strip()
        except Exception as exc:
            self._emit(f"读取飞书通讯录姓名失败：{type(exc).__name__}")
        return ""

    def _direct_message_pages(self, client, chat, message_id):
        from lark_oapi.api.im.v1 import GetMessageRequest, ListMessageRequest

        messages = client.im.v1.message
        if message_id:
            try:
                req = GetMessageRequest.builder().message_id(message_id).with_sender_name(True).build()
                response = call_feishu(self, lambda: messages.get(req))
                if response.success():
                    yield getattr(response.data, "items", None) or ()
            except Exception as exc:
                self._emit(f"读取单条消息的发送者姓名失败：{type(exc).__name__}")
        token = ""
        seen_tokens = set()
        while self._want_running and client is self._lark_client and self._direct_chat_allowed(chat):
            builder = (ListMessageRequest.builder().container_id_type("chat").container_id(chat)
                       .sort_type("ByCreateTimeDesc").page_size(50).with_sender_name(True))
            if token:
                builder.page_token(token)
            try:
                req = builder.build()
                response = call_feishu(self, lambda: messages.list(req))
            except Exception as exc:
                self._emit(f"读取单聊历史的发送者姓名失败：{type(exc).__name__}")
                return
            if not response.success():
                return
            yield getattr(response.data, "items", None) or ()
            token = getattr(response.data, "page_token", "") or ""
            if not getattr(response.data, "has_more", False) or not token or token in seen_tokens:
                return
            seen_tokens.add(token)

    def _fetch_direct_name(self, client, chat, peer, message_id):
        if not self._want_running or client is not self._lark_client or not self.perms.can(peer, "use"):
            return
        who, name, tried_contact = peer, "", False
        for items in self._direct_message_pages(client, chat, message_id):
            for item in items:
                person, label = _person_in_message(item, chat, who)
                if person:
                    who = person
                    if label and label not in {who, "未命名"}:
                        name = label
                        break
            if who and not name and not tried_contact and self._want_running and client is self._lark_client:
                name = self._contact_name(client, who)
                tried_contact = True
            if name:
                break
        if who and not name and not tried_contact and self._want_running and client is self._lark_client:
            name = self._contact_name(client, who)
        if who and self._want_running and client is self._lark_client:
            self._observe_direct_peer(chat, who, name=name, lookup=False, replace_peer=False)
