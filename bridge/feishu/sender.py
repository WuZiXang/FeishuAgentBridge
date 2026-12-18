from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Callable

from bridge.feishu.ack_queue import (
    begin_card_http,
    card_update_superseded,
    end_card_http,
    finish_card_update,
    note_card_sent,
    on_ack_thread,
    reserve_card_update,
    wait_card_ack,
    wait_card_settled,
)
from bridge.feishu.api_call import call_feishu
from bridge.feishu.cards import (
    action_open_targets,
    has_markdown_table,
    post_body,
    result_card,
    split_text,
    status_card,
)
from bridge.feishu.outbox import deliver_outbox, new_outbox_files, ordinary_outbox_file
from bridge.feishu.reply_links import feishu_text
from bridge.feishu.rules import _now_ms, message_create_ms, message_in_known_topic
from bridge.system.running_cards import apply_terminal, begin_terminal, remember_running_card

MAX_REPLY_CHARS = 8000


def message_uuid() -> str:
    """同一次发送接口的重试用同一个值。回复和直接发送各用各的。"""
    return str(uuid.uuid4())


def call_same_uuid(owner: object, call: Callable[[], Any]) -> Any:
    """超时或连接失败时，用同一条已经带上 uuid 的请求再试一次。"""
    try:
        return call()
    except Exception:
        return call()


THREAD_REPLY_UNSUPPORTED = {230071, 230072}


def outbound_uses_thread(
    *,
    chat_type: str,
    reply_mode: str,
    force_topic: bool = False,
    in_known_topic: bool = False,
    conv_id: str = "",
    feishu_chat_id: str = "",
) -> bool:
    """单聊主对话不进话题。单聊和群一样：这一轮被要求开话题，或已经在单独开的话题里，才进话题。群默认再看回复方式。"""
    if (chat_type or "") == "":
        return False
    if (chat_type or "") == "p2p":
        # 主对话上的话题根仍直接回复。不能因为这根带着话题号，就把映射改写到主对话。
        if conv_id and feishu_chat_id and conv_id == feishu_chat_id and not force_topic:
            return False
        return bool(force_topic or in_known_topic)
    if force_topic or in_known_topic:
        return True
    return (reply_mode or "group").strip() != "group"


def _truncate(text: str, limit: int = MAX_REPLY_CHARS) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: limit - 20] + "\n\n…（已截断）"


class SenderMixin:
    def _send_outbox(self, data: Any, outbox: Any, before: dict[str, tuple[int, int]]) -> None:
        if self._lark_client is None:
            return

        def send(msg_type: str, payload: dict[str, Any]) -> None:
            self._send_open_api(data, msg_type, json.dumps(payload, ensure_ascii=False))

        try:
            errors = deliver_outbox(
                self._lark_client,
                outbox,
                before,
                send,
                self._emit,
            )
        except Exception as exc:
            self._emit(f"回传失败: {exc}")
            errors = [f"回传失败: {exc}"]
        for item in errors:
            try:
                self._reply(data, item)
            except Exception as exc:
                self._emit(f"回传失败说明也没发出去: {exc}")

    def _reply(self, data: Any, content: str, *, quote_user: bool = False) -> str:
        text = _truncate(feishu_text(content))
        try:
            return self._reply_open_api(data, text, quote_user=quote_user)
        except Exception as exc:
            self._emit(f"Open API 回复失败: {exc}")
        return ""

    def _reply_open_api(self, data: Any, content: str, *, quote_user: bool = False) -> str:
        return self._send_open_api(data, "post", post_body(content), quote_user=quote_user)

    def _reply_card(
        self,
        data: Any,
        card: dict[str, Any],
        fallback: str = "",
        *,
        quote_user: bool = False,
        running_chat_id: str = "",
    ) -> str:
        try:
            message_id = self._send_open_api(
                data,
                "interactive",
                json.dumps(card, ensure_ascii=False),
                quote_user=quote_user,
            )
        except Exception as exc:
            self._emit(f"发送选择卡片失败，改为文字: {exc}")
            return self._reply(data, fallback or "请直接回复你的选择。", quote_user=quote_user)
        if running_chat_id and message_id:
            remember_running_card(message_id, running_chat_id)
        return message_id

    def _deliver_text(
        self, data: Any, text: str, *, mention_open_ids: list[str] | None = None, require_original_reply: bool = False,
    ) -> bool:
        """结果回复进当前话题，给了 open_id 时第一段 @ 这些人。原消息撤回导致回复失败时，再往群里补发一条。"""
        body = feishu_text(text or "").strip() or "这一轮结束了，没有生成文字。可以直接再留言。"
        chunks = split_text(body, limit=3500) or [body]
        sent = False
        feishu_chat = str(getattr(data.event.message, "chat_id", "") or "")
        def send_piece(piece: str, ids: list[str]) -> bool:
            try:
                if require_original_reply:
                    content = post_body(piece, mention_open_ids=ids)
                    return bool(self._send_open_api(data, "post", content, require_original_reply=True))
                if has_markdown_table(piece) or action_open_targets(piece):
                    try:
                        self._send_open_api(
                            data,
                            "interactive",
                            json.dumps(result_card(piece, mention_open_ids=ids), ensure_ascii=False),
                        )
                    except Exception as card_exc:
                        self._emit(f"表格卡片发送失败，改为富文本在原处再发: {card_exc}")
                        self._send_open_api(data, "post", post_body(piece, mention_open_ids=ids))
                else:
                    self._send_open_api(data, "post", post_body(piece, mention_open_ids=ids))
                return True
            except Exception as exc:
                if require_original_reply:
                    self._emit(f"原回复送达未确认：{exc}")
                    return False
                self._emit(f"话题内发送结果失败，改为发到会话: {exc}")
                try:
                    self._send_chat_post(feishu_chat, piece, mention_open_ids=ids)
                    return True
                except Exception as fallback_exc:
                    self._emit(f"发送结果失败 chat_id={feishu_chat}: {fallback_exc}")
                    return False

        for index, chunk in enumerate(chunks):
            piece = chunk if index == 0 else f"（续）\n{chunk}"
            ids = list(mention_open_ids or []) if index == 0 else []
            if send_piece(piece, ids):
                sent = True
                continue
            if require_original_reply:
                return False
            if ids and send_piece(piece, []):
                sent = True
                continue
            return sent
        return sent

    def _send_chat_post(self, chat_id: str, text: str, *, mention_open_ids: list[str] | None = None) -> str:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        if self._lark_client is None:
            raise RuntimeError("飞书 Open API 客户端未初始化")
        request = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("post")
                .content(post_body(_truncate(feishu_text(text)), mention_open_ids=mention_open_ids))
                .build()
            )
            .build()
        )
        response = call_feishu(self, lambda: self._lark_client.im.v1.message.create(request))
        if not response.success():
            raise RuntimeError(
                f"飞书发消息失败 code={response.code} msg={response.msg} log_id={response.get_log_id()}"
            )
        payload = getattr(response, "data", None)
        return str(getattr(payload, "message_id", "") or "")

    def _patch_post(
        self,
        message_id: str,
        text: str,
        *,
        chat_id: str = "",
        running: bool = False,
        limit: int = 500,
        progress_hold: dict[str, bool] | None = None,
        epoch: int | None = None,
        template: str | None = None,
        subtitle: str = "",
    ) -> str:
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        if not message_id or self._lark_client is None:
            raise RuntimeError("没有可更新的飞书消息")
        # 只有离开进行中才动清单。心跳和「正在继续」是 running=True，不记已结束。
        tracked = not running
        request = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(
                    json.dumps(
                        status_card(
                            _truncate(feishu_text(text), limit),
                            chat_id,
                            running=running,
                            template=template,
                            subtitle=subtitle,
                        ),
                        ensure_ascii=False,
                    )
                )
                .build()
            )
            .build()
        )
        def precheck() -> bool:
            with self._api_lock:
                if self._card_update_blocked(chat_id, running=running, epoch=epoch):
                    return False
                if progress_hold is not None and progress_hold.get("stopped"):
                    return False
            return True

        try:
            if tracked:
                begin_terminal(message_id)
            outcome = self._send_patch_when_clear(
                request,
                message_id=message_id,
                precheck=precheck,
                failure="更新飞书消息失败",
            )
        except Exception:
            if tracked:
                apply_terminal(message_id, "error")
            raise
        if tracked:
            apply_terminal(message_id, outcome)
        return outcome

    def _patch_card(self, message_id: str, card: dict[str, Any]) -> None:
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        if not message_id or self._lark_client is None:
            raise RuntimeError("没有可更新的选择卡片")
        request = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        self._send_patch_when_clear(request, message_id=message_id, failure="更新选择卡片失败")

    def _send_patch_when_clear(
        self,
        request: Any,
        *,
        message_id: str = "",
        precheck: Callable[[], bool] | None = None,
        failure: str,
    ) -> str:
        """点击进行中就不发。卡片刚发出时先让开，避免和第一次点击并行。返回 sent 或 skip。"""
        wait_card_settled(message_id)
        while True:
            if not on_ack_thread():
                wait_card_ack()
            outcome = self._commit_message_patch(
                request,
                precheck=precheck,
                failure=failure,
                message_id=message_id,
            )
            if outcome != "later":
                return outcome or "skip"

    def _commit_message_patch(
        self,
        request: Any,
        *,
        precheck: Callable[[], bool] | None = None,
        failure: str,
        message_id: str = "",
    ) -> str:
        """sent、skip 或 later。later 表示点击已经开始，这次请求没发出去。"""
        if not reserve_card_update():
            return "later"
        try:
            def send() -> str:
                if precheck is not None and not precheck():
                    return "skip"
                if card_update_superseded():
                    return "later"
                http_token = begin_card_http(message_id)
                try:
                    response = self._lark_client.im.v1.message.patch(request)
                finally:
                    end_card_http(http_token)
                if response is None or not response.success():
                    code = getattr(response, "code", "")
                    msg = getattr(response, "msg", "")
                    log_id = response.get_log_id() if response is not None and hasattr(response, "get_log_id") else ""
                    raise RuntimeError(f"{failure} code={code} msg={msg} log_id={log_id}")
                return "sent"

            return call_feishu(self, send)
        finally:
            finish_card_update()

    def _flush_outbox(
        self,
        data: Any,
        outbox: Any,
        before: dict[str, tuple[int, int]],
        sent: dict[str, tuple[int, bytes]] | None = None,
        only: Path | None = None,
        *,
        files: list[Path] | None = None,
        delivered: set[str] | None = None,
    ) -> list[str]:
        if self._lark_client is None:
            pending = files if files is not None else new_outbox_files(outbox, before)
            if only is not None:
                pending = [path for path in pending if path == only]
            return [f"{path.name} 未发回飞书：文件发送客户端不可用。" for path in pending]

        def send(msg_type: str, payload: dict[str, Any]) -> None:
            receipt = self._send_open_api(data, msg_type, json.dumps(payload, ensure_ascii=False))
            if not receipt:
                raise RuntimeError("未收到飞书文件消息回执")

        try:
            errors = deliver_outbox(
                self._lark_client,
                outbox,
                before,
                send,
                self._emit,
                sent,
                only=only,
                files=files,
                delivered=delivered,
            )
        except Exception as exc:
            return [f"回传失败: {exc}"]
        return errors

    def _push_image(
        self,
        data: Any,
        outbox: Any,
        before: dict[str, tuple[int, int]],
        sent: dict[str, tuple[int, bytes]] | None,
        path: str,
        description: str,
        delivered: set[str] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        import shutil
        from pathlib import Path

        src = Path(path)
        target = None
        if src.is_file():
            dest = Path(outbox) / src.name
            if dest.resolve() != dest.absolute() or (dest.exists() and not ordinary_outbox_file(dest)):
                self._reply(data, "图片未发出：发件箱目标不是本轮目录里的普通文件。")
                return
            if src.resolve() != dest.resolve():
                try:
                    shutil.copy2(src, dest)
                except Exception as exc:
                    self._emit(f"复制图片到发件箱失败: {exc}")
                    self._reply(data, f"图片 {src.name} 未发回飞书：复制到发件箱失败。")
                    return
            if dest.is_file():
                target = dest
        if description:
            self._reply(data, description)
        if target is None:
            return
        for item in self._flush_outbox(data, outbox, before, sent, only=target, delivered=delivered):
            if on_notice is None:
                self._reply(data, item)
            else:
                on_notice(item)

    def _reply_in_topic(
        self,
        message_id: str,
        msg_type: str,
        content: str,
        *,
        use_thread: bool = True,
        require_original_reply: bool = False,
    ) -> Any:
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        def send(in_thread: bool) -> Any:
            body = ReplyMessageRequestBody.builder().msg_type(msg_type).content(content).uuid(message_uuid())
            if in_thread:
                body = body.reply_in_thread(True)
            request = (
                ReplyMessageRequest.builder()
                .message_id(message_id)
                .request_body(body.build())
                .build()
            )
            return call_same_uuid(self, lambda: call_feishu(self, lambda: self._lark_client.im.v1.message.reply(request)))

        if not use_thread:
            return send(False)
        response = send(True)
        try:
            code = int(getattr(response, "code", 0) or 0)
        except (TypeError, ValueError):
            code = 0
        if require_original_reply or response.success() or code not in THREAD_REPLY_UNSUPPORTED:
            return response
        self._emit(f"这个会话不支持话题回复 code={code}，改为普通回复")
        return send(False)

    def _send_open_api(
        self,
        data: Any,
        msg_type: str,
        content: str,
        *,
        quote_user: bool = False,
        require_original_reply: bool = False,
    ) -> str:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        if self._lark_client is None:
            raise RuntimeError("飞书 Open API 客户端未初始化")

        chat_type = data.event.message.chat_type
        conv_id = self._session_id(data)
        seq = self.store.expected_generation(conv_id)
        user_mid = str(getattr(data.event.message, "message_id", "") or "")
        status_mid = "" if quote_user else (self._status_ids.get(conv_id) or "")
        reply_to = status_mid or user_mid
        use_thread = outbound_uses_thread(
            chat_type=str(chat_type or ""),
            reply_mode=self._message_reply_mode(data.event.message),
            force_topic=conv_id in self._force_topic,
            in_known_topic=message_in_known_topic(
                data.event.message,
                known_threads=set(self._thread_conv),
                topic_roots=self._topic_roots,
            ),
            conv_id=conv_id,
            feishu_chat_id=str(getattr(data.event.message, "chat_id", "") or ""),
        )
        response = None
        if reply_to:
            response = self._reply_in_topic(
                reply_to,
                msg_type,
                content,
                use_thread=use_thread,
                require_original_reply=require_original_reply,
            )
        if response is None or not response.success():
            if require_original_reply:
                raise RuntimeError(f"原位置回复失败 code={getattr(response, 'code', '')}")
            if response is not None:
                self._emit(
                    f"引用回复失败 code={getattr(response, 'code', '')}，改为直接发到会话"
                )
            request = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(data.event.message.chat_id)
                    .msg_type(msg_type)
                    .content(content)
                    .uuid(message_uuid())
                    .build()
                )
                .build()
            )
            response = call_same_uuid(
                self, lambda: call_feishu(self, lambda: self._lark_client.im.v1.message.create(request))
            )

        if not response.success():
            raise RuntimeError(
                f"飞书发消息失败 code={response.code} msg={response.msg} log_id={response.get_log_id()}"
            )
        payload = getattr(response, "data", None)
        message_id = str(getattr(payload, "message_id", "") or "")
        if msg_type == "interactive" and message_id:
            note_card_sent(message_id)
        thread_id = str(getattr(payload, "thread_id", "") or "")
        with self.store.generation(conv_id, seq):
            if self.store.is_stale(conv_id):
                return message_id
            if use_thread and thread_id:
                since = message_create_ms(data.event.message) or _now_ms()
                feishu_chat = str(data.event.message.chat_id or "")
                sent_chat_type = str(data.event.message.chat_type or "group")
                self._remember_thread(
                    conv_id,
                    thread_id,
                    feishu_chat,
                    sent_chat_type,
                    since_ms=since,
                )
                if sent_chat_type == "p2p" or self.group_reply_mode(feishu_chat) == "group":
                    root = str(getattr(data.event.message, "root_id", "") or "") or str(
                        getattr(data.event.message, "message_id", "") or ""
                    )
                    if root.startswith("om_"):
                        self._topic_roots.add(root)
                        self._topic_root_group[root] = feishu_chat
                    self.store.add_group_topic(
                        feishu_chat,
                        thread_id=thread_id,
                        root_id=root,
                        conv_id=conv_id,
                        chat_type=sent_chat_type if sent_chat_type in {"p2p", "group"} else "",
                    )
            if message_id:
                self._mark_seen(str(data.event.message.chat_id or ""), message_id)
                self.store.stage_outbound_message(conv_id, message_id)
        return message_id

    def _react(self, data: Any, emoji_type: str) -> bool:
        """给用户这条消息加一个表情回应。没有权限或发送失败时返回 False，由调用方改发文字。"""
        message_id = str(getattr(data.event.message, "message_id", "") or "")
        return self._react_to_message(message_id, emoji_type)

    def _react_to_message(self, message_id: str, emoji_type: str) -> bool:
        """按消息编号添加表情，成功时返回 True。"""
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
        )

        client = self._lark_client
        if client is None or not message_id.startswith("om_"):
            return False
        request = (
            CreateMessageReactionRequest.builder()
            .message_id(message_id)
            .request_body(
                CreateMessageReactionRequestBody.builder()
                .reaction_type(Emoji.builder().emoji_type(emoji_type).build())
                .build()
            )
            .build()
        )
        try:
            response = call_feishu(self, lambda: client.im.v1.message_reaction.create(request))
        except Exception as exc:
            self._emit(f"表情回应失败: {exc}")
            return False
        if not response.success():
            self._emit(f"表情回应失败 code={response.code} msg={response.msg}")
            return False
        return True
