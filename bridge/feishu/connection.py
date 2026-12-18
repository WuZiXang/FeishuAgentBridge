from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

from bridge.paths import bridge_temp_dir

from bridge.feishu.ack_queue import (
    arm_card_updates,
    begin_card_ack,
    card_http_inflight,
    disarm_card_updates,
    finish_card_ack,
    mark_ack_thread,
    note_form_submit_ack,
    unmark_ack_thread,
    wait_card_http_idle,
)
from bridge.feishu.rules import CARD_CLICK_MISSED, RECONNECT_INITIAL_SEC, set_bot_name


def _sender_marks(sender: Any) -> set[str]:
    """事件和历史列表里，能用来认出发送者的 id。"""
    marks: set[str] = set()
    if sender is None:
        return marks
    for attr in ("id", "open_id", "app_id", "open_bot_id"):
        value = str(getattr(sender, attr, "") or "").strip()
        if value:
            marks.add(value)
    ident = getattr(sender, "sender_id", None)
    if isinstance(ident, str):
        value = ident.strip()
        if value:
            marks.add(value)
    elif ident is not None:
        for attr in ("open_id", "user_id", "union_id", "app_id"):
            value = str(getattr(ident, attr, "") or "").strip()
            if value:
                marks.add(value)
    return marks

RECONNECT_MAX_SEC = 60.0
RECONNECT_BACKOFF = 2.0
RECONNECT_RESET_AFTER_SEC = 10.0
# 普通消息在长连接线程上超过这个时间就记一行。卡片点击每次都记。
SLOW_EVENT_MS = 200


def _callback_created_ms(payload: bytes | None) -> int | None:
    """飞书事件头里的 create_time，毫秒。读不到就返回 None，不猜。"""
    if not payload:
        return None
    try:
        data = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    header = data.get("header")
    raw = header.get("create_time") if isinstance(header, dict) else None
    if raw is None:
        raw = data.get("create_time")
    try:
        created = int(raw)
    except (TypeError, ValueError):
        return None
    if created > 10_000_000_000_000:
        created //= 1000
    elif 0 < created < 10_000_000_000:
        created *= 1000
    return created


_CARD_ACTION_EVENT = "card.action.trigger"


def _is_card_action(payload: bytes | None) -> bool:
    """卡片点击是不是装在事件帧里。

    用 register_p2_card_action_trigger 订阅的点击，飞书按 event 帧下发，不是 card 帧。
    只认 card 帧时，回执保护整段不生效：改卡片和回执并行，客户端报 200671，卡片弹回点击前的样子。
    """
    if not payload or _CARD_ACTION_EVENT.encode() not in payload:
        return False
    try:
        data = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return False
    header = data.get("header") if isinstance(data, dict) else None
    return isinstance(header, dict) and str(header.get("event_type") or "") == _CARD_ACTION_EVENT


def _age_ms(created_ms: int | None, now_ms: int | None = None) -> int | None:
    if created_ms is None:
        return None
    now = int(time.time() * 1000) if now_ms is None else now_ms
    return now - created_ms


def _card_action_brief(payload: bytes | None) -> str:
    """只记动作种类和点的是哪张卡。表单里填了什么不写进日志。"""
    kind, option, has_form, message_id = "-", "", False, ""
    try:
        data = json.loads(payload or b"")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, dict):
        event = data.get("event")
        if isinstance(event, dict):
            action = event.get("action")
            if isinstance(action, dict):
                value = action.get("value")
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except json.JSONDecodeError:
                        value = {}
                if isinstance(value, dict):
                    kind = str(value.get("k") or "-")[:40] or "-"
                    option = str(value.get("o") or "")[:40]
                form = action.get("form_value")
                has_form = isinstance(form, dict) and bool(form)
            context = event.get("context")
            if isinstance(context, dict):
                message_id = str(context.get("open_message_id") or "")[:80]
    action_text = kind if not option else f"{kind}/{option}"
    return f"动作={action_text} 表单={'是' if has_form else '否'} 卡片={message_id or '-'}"


def format_card_ack_line(
    *,
    age_at_start: int | None,
    age_at_write: int | None,
    callback_ms: int,
    wait_ms: int,
    write_ms: int,
    inflight: list[str],
    overlapped: bool,
    brief: str,
    code: int,
    error: str = "",
) -> str:
    """一次卡片点击的回执耗时。开始已过是飞书发出回调到本机开始处理；写出已过是到回执写完。"""

    def shown(value: int | None) -> str:
        return "-" if value is None else str(value)

    if inflight:
        wire = f"{len(inflight)} {' '.join(inflight[:4])}"
    else:
        wire = "无"
    line = (
        f"卡片回执 开始已过={shown(age_at_start)}ms 写出已过={shown(age_at_write)}ms "
        f"回调={callback_ms}ms 等更新={wait_ms}ms 写出={write_ms}ms "
        f"网上={wire} overlapped={'是' if overlapped else '否'} {brief} code={code}"
    )
    if error:
        line += f" 写出失败={error[:180]}"
    return line


def _report_ws(owner: Any, text: str) -> None:
    report = getattr(owner, "_report_card_error", None)
    if not callable(report) or not text:
        return
    try:
        report(text)
    except Exception:
        pass


def patch_lark_card_callback() -> None:
    """飞书长连接里，卡片点击是 CARD 帧。锁定的 lark-oapi 1.7.3 仍直接丢掉，回调永远不会执行。"""
    import http
    import time

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.core.const import UTF_8
    from lark_oapi.core.json import JSON
    from lark_oapi.core.log import logger
    from lark_oapi.ws.const import HEADER_BIZ_RT, HEADER_MESSAGE_ID, HEADER_SEQ, HEADER_SUM, HEADER_TRACE_ID, HEADER_TYPE
    from lark_oapi.ws.enum import MessageType
    from lark_oapi.ws.model import Response

    if getattr(ws_mod.Client, "_feishu_card_patched", False):
        return

    async def _handle_data_frame(self, frame) -> None:
        headers = frame.headers
        msg_id = ws_mod._get_by_key(headers, HEADER_MESSAGE_ID)
        trace_id = ws_mod._get_by_key(headers, HEADER_TRACE_ID)
        part_count = ws_mod._get_by_key(headers, HEADER_SUM)
        seq = ws_mod._get_by_key(headers, HEADER_SEQ)
        type_ = ws_mod._get_by_key(headers, HEADER_TYPE)
        payload = frame.payload
        if int(part_count) > 1:
            payload = self._combine(msg_id, int(part_count), int(seq), payload)
            if payload is None:
                return
        message_type = MessageType(type_)
        is_card = message_type == MessageType.CARD or (
            message_type == MessageType.EVENT and _is_card_action(payload)
        )
        response = Response(code=http.HTTPStatus.OK)
        handled = False
        pending = None
        token = None
        ack_gen = 0
        ack_token = None
        overlapped = False
        created_ms = _callback_created_ms(payload) if is_card else None
        age_at_start = _age_ms(created_ms)
        brief = _card_action_brief(payload) if is_card else ""
        inflight: list[str] = []
        callback_ms = 0
        wait_ms = 0
        write_ms = 0
        write_error = ""
        if is_card:
            pending, token = arm_card_updates()
            ack_gen = begin_card_ack()
            ack_token = mark_ack_thread()
        try:
            callback_started = time.monotonic()
            try:
                started = int(round(time.time() * 1000))
                if message_type not in (MessageType.EVENT, MessageType.CARD):
                    return
                result = self._event_handler._do_without_validation(payload)
                callback_ms = int((time.monotonic() - callback_started) * 1000)
                handled = True
                header = headers.add()
                header.key = HEADER_BIZ_RT
                header.value = str(int(round(time.time() * 1000)) - started)
                if result is not None:
                    response.data = __import__("base64").b64encode(JSON.marshal(result).encode(UTF_8))
            except Exception as exc:
                callback_ms = int((time.monotonic() - callback_started) * 1000)
                logger.error(
                    self._fmt_log(
                        "handle message failed, message_type: {}, message_id: {}, trace_id: {}, err: {}",
                        message_type.value,
                        msg_id,
                        trace_id,
                        exc,
                    )
                )
                _report_ws(self, f"卡片回执失败 {type(exc).__name__}: {exc}")
                # 200671 是回执状态不是 200。卡片点击只要把 500 送回去，客户端就弹出这个码。
                # 处理函数还没返回时，选择没记下，提示再点一次。已经返回之后才失败，选择还在。
                if is_card:
                    content = "已收到" if handled else CARD_CLICK_MISSED
                    fallback = json.dumps({"toast": {"type": "info", "content": content}}, ensure_ascii=False)
                    response = Response(code=http.HTTPStatus.OK)
                    response.data = __import__("base64").b64encode(fallback.encode(UTF_8))
                else:
                    response = Response(code=http.HTTPStatus.INTERNAL_SERVER_ERROR)
            if message_type not in (MessageType.EVENT, MessageType.CARD):
                return
            # 只等已经进入 HTTP 的更新。到点还没结束也先回执，避免拖过 3 秒。
            if is_card:
                inflight = card_http_inflight()
                wait_started = time.monotonic()
                overlapped = not await asyncio.to_thread(wait_card_http_idle)
                wait_ms = int((time.monotonic() - wait_started) * 1000)
                _report_ws(self, note_form_submit_ack(on_wire=overlapped, overlapped=overlapped))
            elif callback_ms >= SLOW_EVENT_MS:
                _report_ws(self, f"事件处理耗时={callback_ms}ms type={message_type.value}")
            frame.payload = JSON.marshal(response).encode(UTF_8)
            write_started = time.monotonic()
            try:
                await self._write_message(frame.SerializeToString())
            except Exception as exc:
                write_error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                write_ms = int((time.monotonic() - write_started) * 1000)
        finally:
            if is_card:
                _report_ws(
                    self,
                    format_card_ack_line(
                        age_at_start=age_at_start,
                        age_at_write=_age_ms(created_ms),
                        callback_ms=callback_ms,
                        wait_ms=wait_ms,
                        write_ms=write_ms,
                        inflight=inflight,
                        overlapped=overlapped,
                        brief=brief,
                        code=int(getattr(response, "code", 0) or 0),
                        error=write_error,
                    ),
                )
            if token is not None:
                disarm_card_updates(token)
            if ack_token is not None:
                unmark_ack_thread(ack_token)
            # 回执写上长连接之后再静默一会儿。飞书先收完回执，才改卡片。
            # overlapped 时，延迟更新先等网上那次请求结束，再静默。
            if ack_gen:
                finish_card_ack(ack_gen, pending, overlapped=overlapped)

    ws_mod.Client._handle_data_frame = _handle_data_frame
    ws_mod.Client._feishu_card_patched = True


class ConnectionMixin:
    def _ws_loop(self, generation: int) -> None:
        attempt = 0
        while True:
            with self._stop_lock:
                if self._ws_generation != generation or not self._want_running:
                    break
            client: Any = None
            started_at = time.time()
            try:
                client = self._create_ws_client()
                with self._stop_lock:
                    if self._ws_generation != generation or not self._want_running:
                        break
                    self._ws_client = client
                    self._running = True
                if attempt > 0:
                    self._emit(f"飞书长连接第 {attempt + 1} 次自动重连…")
                    self._on_status("reconnecting")
                client.start()
                exit_msg = "飞书长连接已断开"
            except Exception as exc:
                exit_msg = f"飞书长连接退出: {exc}"
            finally:
                with self._stop_lock:
                    self._running = False
                    if self._ws_client is client:
                        self._ws_client = None
                if client is not None and self._want_running:
                    try:
                        self._stop_ws_client(client)
                    except Exception:
                        pass

            with self._stop_lock:
                if self._ws_generation != generation or not self._want_running:
                    break
            if time.time() - started_at >= RECONNECT_RESET_AFTER_SEC:
                self._reconnect_delay = RECONNECT_INITIAL_SEC
                attempt = 0
            attempt += 1
            delay = self._reconnect_delay
            self._reconnect_delay = min(delay * RECONNECT_BACKOFF, RECONNECT_MAX_SEC)
            self._emit(f"{exit_msg}，{delay:.0f}s 后自动重连（第 {attempt} 次）")
            self._on_status("reconnecting")
            if not self._interruptible_sleep(delay):
                break

        with self._stop_lock:
            mine = self._ws_generation == generation
            if mine:
                self._running = False
                if self._ws_thread is threading.current_thread():
                    self._ws_thread = None
        if mine and not self._want_running:
            self._on_status("stopped")

    def _stop_ws_client(self, client: Any = None) -> None:
        if client is None:
            client = self._ws_client
            self._ws_client = None
        if client is None:
            return
        setattr(client, "_auto_reconnect", False)
        try:
            import lark_oapi.ws.client as ws_mod

            loop = getattr(ws_mod, "loop", None)
            disconnect = getattr(client, "_disconnect", None)
            if loop is None:
                return

            def _halt() -> None:
                if callable(disconnect):
                    try:
                        loop.create_task(disconnect())
                    except Exception:
                        pass
                for task in asyncio.all_tasks(loop):
                    task.cancel()

            if loop.is_running():
                loop.call_soon_threadsafe(_halt)
            elif callable(disconnect):
                try:
                    loop.run_until_complete(disconnect())
                except Exception:
                    pass
        except Exception as exc:
            self._emit(f"关闭飞书连接时出错: {exc}")

    def _create_ws_client(self) -> Any:
        import lark_oapi as lark

        self._prepare_ws_loop()
        client = lark.ws.Client(
            self.config.app_id,
            self.config.app_secret,
            event_handler=self._event_handler,
            log_level=lark.LogLevel.INFO,
            auto_reconnect=True,
        )
        client.on_reconnecting = self._on_ws_reconnecting
        client.on_reconnected = self._on_ws_reconnected
        client._report_card_error = self._emit
        self._wrap_ws_connect(client)
        self._wrap_ws_reconnect(client)
        return client

    def _consume_restart_notice(self) -> None:
        """长连接接通后，把重启脚本留下的一条完成通知发到指定会话。"""
        path = bridge_temp_dir() / "restart_notice.json"
        if not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            self._emit(f"重启通知读不了: {exc}")
            return
        chat_id = str(payload.get("chat_id") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not text or not self._known_chat_allowed(chat_id):
            return
        try:
            self._send_chat_post(chat_id, text)
        except Exception as exc:
            self._emit(f"重启通知发送失败: {exc}")
            return
        try:
            path.unlink()
        except OSError as exc:
            self._emit(f"重启通知文件没删掉: {exc}")
        self._emit("已发出重启完成通知")

    def _close_restarted_cards(self) -> None:
        """重启标记还在时，把清单里仍显示处理中的进度卡改成断开。不读重启通知文件。"""
        from bridge.system.running_cards import (
            DISCONNECT_TEXT,
            classify_restart_cards,
            clear_close_cards,
        )

        kind, cards = classify_restart_cards()
        if kind == "absent":
            return
        if kind == "unreadable":
            self._emit("重启前的进行中卡片读不了，下次启动再改")
            return
        if kind == "empty":
            clear_close_cards()
            return
        failed = False
        for message_id, chat_id in cards.items():
            try:
                outcome = self._patch_post(
                    message_id,
                    DISCONNECT_TEXT,
                    chat_id=chat_id,
                    running=False,
                    template="grey",
                    subtitle="已断开",
                )
            except Exception as exc:
                failed = True
                self._emit(f"重启后改卡片失败 message_id={message_id}: {exc}")
                continue
            if outcome != "sent":
                failed = True
                self._emit(f"重启后卡片没有改上 message_id={message_id} outcome={outcome}")
        if not failed:
            clear_close_cards()
            self._emit(f"已把重启前仍在执行的进度卡片改成断开，共 {len(cards)} 张")

    def _wrap_ws_connect(self, client: Any) -> None:
        orig = getattr(client, "_connect", None)
        if not callable(orig) or getattr(client, "_app_connect_wrapped", False):
            return

        async def _connect_wrapper():
            await orig()
            if not self._want_running or getattr(client, "_conn", None) is None:
                return
            self._reconnect_delay = RECONNECT_INITIAL_SEC
            self._on_status("running")
            if not getattr(client, "_app_connected_logged", False):
                setattr(client, "_app_connected_logged", True)
                self._emit("飞书长连接已接通")
                self._ensure_executor().submit(self._consume_restart_notice)
                self._ensure_executor().submit(self._close_restarted_cards)

        client._connect = _connect_wrapper
        setattr(client, "_app_connect_wrapped", True)

    def _wrap_ws_reconnect(self, client: Any) -> None:
        orig = getattr(client, "_reconnect", None)
        if not callable(orig) or getattr(client, "_app_reconnect_wrapped", False):
            return

        async def _reconnect_wrapper():
            try:
                await orig()
            except Exception as exc:
                self._emit(f"SDK 内部重连失败: {exc}")
                self._force_ws_start_exit()
                raise

        client._reconnect = _reconnect_wrapper
        setattr(client, "_app_reconnect_wrapped", True)

    def _force_ws_start_exit(self) -> None:
        try:
            import lark_oapi.ws.client as ws_mod

            loop = getattr(ws_mod, "loop", None)
            if loop is None or not loop.is_running():
                return

            def _halt() -> None:
                for task in asyncio.all_tasks(loop):
                    if not task.done():
                        task.cancel()

            loop.call_soon_threadsafe(_halt)
        except Exception as exc:
            self._emit(f"中断飞书长连接时出错: {exc}")

    def _prepare_ws_loop(self) -> None:
        try:
            import lark_oapi.ws.client as ws_mod
        except Exception:
            return
        loop = getattr(ws_mod, "loop", None)
        try:
            closed = loop is None or loop.is_closed()
        except Exception:
            closed = True
        if not closed:
            try:
                asyncio.set_event_loop(loop)
            except Exception:
                pass
            return
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        ws_mod.loop = new_loop

    def _on_ws_reconnecting(self) -> None:
        if not self._want_running:
            return
        self._emit("飞书长连接已断开，正在自动重连…")
        self._on_status("reconnecting")

    def _on_ws_reconnected(self) -> None:
        if not self._want_running:
            return
        self._reconnect_delay = RECONNECT_INITIAL_SEC
        self._emit("飞书长连接已恢复")
        self._on_status("running")

    def _interruptible_sleep(self, seconds: float) -> bool:
        if not self._want_running:
            return False
        return not self._reconnect_wait.wait(timeout=seconds)

    def _own_sender_marks(self) -> set[str]:
        """自己的身份只来自启动时的机器人信息，和 config 里的 app_id。"""
        marks: set[str] = set()
        open_id = str(getattr(self, "_bot_open_id", "") or "").strip()
        app_id = str(getattr(getattr(self, "config", None), "app_id", "") or "").strip()
        if open_id:
            marks.add(open_id)
        if app_id:
            marks.add(app_id)
        return marks

    def _is_own_app_sender(self, sender: Any) -> bool:
        return bool(_sender_marks(sender) & self._own_sender_marks())

    def _load_bot_open_id(self) -> None:
        if self._lark_client is None:
            return
        try:
            import lark_oapi as lark

            request = (
                lark.BaseRequest.builder()
                .http_method(lark.HttpMethod.GET)
                .uri("/open-apis/bot/v3/info")
                .token_types({lark.AccessTokenType.TENANT})
                .build()
            )
            response = self._lark_client.request(request)
            raw_resp = getattr(response, "raw", None)
            payload = raw_resp.content if raw_resp is not None else b""
            data = json.loads(payload.decode("utf-8")) if payload else {}
            bot = data.get("bot") or {}
            set_bot_name(str(bot.get("app_name") or ""))
            open_id = str(bot.get("open_id") or "").strip()
            current = str(getattr(self, "_bot_open_id", "") or "").strip()
            if not open_id or current:
                return
            self._bot_open_id = open_id
            from bridge.feishu.mentions import note_bot_open_id

            note_bot_open_id(open_id)
            self._emit("已识别机器人身份，之后按是否 @ 到这个机器人判断")
        except Exception as exc:
            self._emit(f"读取机器人身份失败，群里只识别明确提到此应用的消息: {exc}")
