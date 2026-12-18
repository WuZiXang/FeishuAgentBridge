from __future__ import annotations

import threading
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from bridge.config import AppConfig
from bridge.router import RuntimeRouter
from bridge.feishu.commands import CommandsMixin
from bridge.feishu.connection import ConnectionMixin, patch_lark_card_callback
from bridge.feishu.gate import TurnGate
from bridge.feishu.intake import IntakeMixin
from bridge.feishu.peers import DirectPeersMixin
from bridge.feishu.media.parse import attach_raw_event_hook, keep_quote_event_fields
from bridge.feishu.rules import RECONNECT_INITIAL_SEC, _now_ms
from bridge.feishu.sender import SenderMixin
from bridge.feishu.topics import TopicsMixin
from bridge.feishu.turn import TurnMixin
from bridge.permissions import Permissions
from bridge.store import SessionStore

LogFn = Callable[[str], None]
StatusFn = Callable[[str], None]


class FeishuBot(ConnectionMixin, TopicsMixin, DirectPeersMixin, IntakeMixin, CommandsMixin, TurnMixin, SenderMixin):
    def __init__(
        self,
        config: AppConfig,
        store: SessionStore,
        runtime: RuntimeRouter,
        log: LogFn | None = None,
        on_sessions_changed: Callable[[], None] | None = None,
        on_status: StatusFn | None = None,
        perms: Permissions | None = None,
        on_people_changed: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runtime = runtime
        # 每个用户的能力项。每次判断都看 data\users.json 有没有变，窗口里改完马上生效。
        self.perms = perms if perms is not None else Permissions(config.owner_open_ids)
        # 最近被挡掉的人，窗口「用户」页拿来登记。只留最近 50 个。
        self.denied_senders: dict[str, dict[str, str]] = {}
        self._log = log or (lambda _msg: None)
        self._on_sessions_changed = on_sessions_changed or (lambda: None)
        self._on_people_changed = on_people_changed or (lambda: None)
        self._on_status = on_status or (lambda _status: None)
        self._executor: ThreadPoolExecutor | None = None
        self._people_executor: ThreadPoolExecutor | None = None
        self._stop_lock = threading.Lock()
        self._next_agent_cleanup = 0.0
        self._ws_client = None
        self._lark_client = None
        self._event_handler = None
        self._ws_thread: threading.Thread | None = None
        self._ws_generation = 0
        self._running = False
        self._want_running = False
        self._reconnect_wait = threading.Event()
        self._reconnect_delay = RECONNECT_INITIAL_SEC
        self._cache_lock = threading.Lock()
        self._chat_locks_guard = threading.Lock()
        self._chat_locks: dict[str, threading.Lock] = {}
        self._processed_messages: dict[str, dict[str, float]] = defaultdict(dict)
        self._happy_reactions: dict[str, float] = {}
        self._accept_after_ms = 0
        self._chat_accept_after: dict[str, int] = {}
        self._api_lock = threading.Lock()
        self._http_lock = threading.Lock()
        self._p2p_http_lock = threading.Lock()
        self._lane_lock = threading.Lock()
        self._queues: dict[str, deque] = {}
        self._lane_alive: set[str] = set()
        self._gen: dict[str, int] = {}
        # /stopall 的代数。和 _gen 分开：_gen 变了表示开了新对话，那一轮的结果和对话都要丢；
        # 这个变了只表示还没开始的不再执行，正在跑的那一轮照常按停止收尾，对话保留。
        self._halt: dict[str, int] = {}
        self._gates: dict[str, TurnGate] = {}
        self._gate_lock = threading.Lock()
        self._status_ids: dict[str, str] = {}
        self._card_epoch: dict[str, int] = {}
        self._progress_hold: dict[str, dict[str, bool]] = {}
        self._progress_views: dict[str, dict[str, Any]] = {}
        self._quote_pending: dict[str, dict] = {}
        self._bot_open_id = ""
        self._active_convs: set[str] = set()
        self._thread_conv: dict[str, str] = {}
        self._conv_thread: dict[str, str] = {}
        self._conv_meta: dict[str, dict[str, str]] = {}
        self._thread_since: dict[str, int] = {}
        self._thread_polled: dict[str, int] = {}
        self._p2p_polled: dict[str, int] = {}
        self._p2p_due: dict[str, float] = {}
        self._direct_name_due: dict[tuple[str, bool], float] = {}
        self._listed_peer_names: dict[str, tuple[str, str]] = {}
        self._group_polled: dict[str, int] = {}
        self._joined_group_ids: list[str] = []
        self._joined_group_names: dict[str, str] = {}
        self._joined_groups_ok = False
        self._left_ids: set[str] = set()
        self._left_generation = 0
        self._join_seq = 0
        self._join_token: dict[str, int] = {}
        self._groups_write_generation = 0
        self._thread_active: dict[str, int] = {}
        self._thread_next_poll: dict[str, float] = {}
        self._thread_dormant: set[str] = set()
        self._thread_lock = threading.RLock()
        self._last_inbox_cleanup = 0.0
        self._poll_thread: threading.Thread | None = None
        self._p2p_poll_thread: threading.Thread | None = None
        self._p2p_poll_generation = 0
        self._poll_generation = 0
        self._poll_warned = False
        self._poll_denied_threads: set[str] = set()
        self._pending_rebind: dict[str, str] = {}
        self._pending_new_topic: dict[str, str] = {}
        self._force_topic: set[str] = set()
        self._topic_roots: set[str] = set()
        self._topic_root_group: dict[str, str] = {}

    @property
    def running(self) -> bool:
        return self._running

    @property
    def want_running(self) -> bool:
        return self._want_running

    def _emit(self, message: str) -> None:
        self._log(message)

    def _notify_sessions(self) -> None:
        try:
            self._on_sessions_changed()
        except Exception:
            pass

    def _chat_lock(self, chat_id: str) -> threading.Lock:
        with self._chat_locks_guard:
            lock = self._chat_locks.get(chat_id)
            if lock is None:
                lock = threading.Lock()
                self._chat_locks[chat_id] = lock
            return lock

    def _ensure_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=8,
                thread_name_prefix="feishu_bridge",
            )
        return self._executor

    def mark_listen_start(self) -> None:
        """记下开始监听的时间。此时间之前的飞书事件一律不回复。"""
        self._accept_after_ms = _now_ms()
        self._emit("已记下监听起点，只回复这之后的新消息")

    def start(self) -> None:
        import lark_oapi as lark

        patch_lark_card_callback()
        keep_quote_event_fields()
        with self._stop_lock:
            if self._want_running and self._ws_thread is not None and self._ws_thread.is_alive():
                return
            old_thread = self._ws_thread
        if old_thread is not None and old_thread.is_alive() and old_thread is not threading.current_thread():
            self._stop_ws_client(self._ws_client)
            old_thread.join(timeout=3)
            if old_thread.is_alive():
                raise RuntimeError("上一根飞书长连接线程还没退出，请稍后重试启动")

        if self._accept_after_ms <= 0:
            self.mark_listen_start()
        from bridge.feishu.http_pool import bind_p2p_transport, install_lark_http_session

        install_lark_http_session()
        self._ensure_executor()
        self._lark_client = (
            lark.Client.builder()
            .app_id(self.config.app_id)
            .app_secret(self.config.app_secret)
            .build()
        )
        # 获取消息里 @ 自己返回 app_id。开收之前记下；bot info 失败时这一个仍然有效。
        from bridge.feishu.mentions import note_bot_app_id

        note_bot_app_id(self.config.app_id)
        builder = lark.EventDispatcherHandler.builder("", "")
        for name in (
            "register_p2_im_message_message_read_v1",
            "register_p2_im_message_reaction_deleted_v1",
        ):
            register = getattr(builder, name, None)
            if callable(register):
                builder = register(lambda _data: None)
        card_register = getattr(builder, "register_p2_card_action_trigger", None)
        if callable(card_register):
            builder = card_register(self._on_card)
        for name, handler in (
            ("register_p2_im_chat_access_event_bot_p2p_chat_entered_v1", self._on_p2p_entered),
            ("register_p2_im_message_reaction_created_v1", self._on_reaction_created),
            ("register_p2_im_chat_member_bot_added_v1", self._on_bot_added),
            ("register_p2_im_chat_member_bot_deleted_v1", self._on_bot_deleted),
        ):
            register = getattr(builder, name, None)
            if callable(register):
                builder = register(handler)
        event_handler = builder.register_p2_im_message_receive_v1(self._on_message).build()
        attach_raw_event_hook(event_handler)
        self._event_handler = event_handler
        with self._stop_lock:
            self._want_running = True
            if self._people_executor is None:
                self._people_executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="feishu_people", initializer=bind_p2p_transport
                )
            self._reconnect_wait.clear()
            self._reconnect_delay = RECONNECT_INITIAL_SEC
            self._ws_generation += 1
            generation = self._ws_generation
            self._running = True
            self._ws_thread = threading.Thread(
                target=self._ws_loop,
                args=(generation,),
                name="feishu_ws",
                daemon=True,
            )
            thread = self._ws_thread
        try:
            thread.start()
        except Exception:
            with self._stop_lock:
                if self._ws_generation == generation:
                    self._want_running = False
                    self._running = False
                    self._ws_client = None
                    self._ws_thread = None
            raise
        self._load_bot_open_id()
        self._restore_threads()
        with self._stop_lock:
            if self._people_executor is not None and self._ws_generation == generation:
                self._people_executor.submit(self._restore_direct_people)
        self._start_topic_poll()
        self._emit("飞书长连接已启动")

    def stop(self) -> None:
        with self._stop_lock:
            self._want_running = False
            self._reconnect_wait.set()
            self._running = False
            client = self._ws_client
            self._ws_client = None
            self._lark_client = None
            thread = self._ws_thread
            self._ws_thread = None
            poll = self._poll_thread
            self._poll_thread = None
            p2p_poll = self._p2p_poll_thread
            self._p2p_poll_thread = None
            if self._people_executor is not None:
                self._people_executor.shutdown(wait=False, cancel_futures=True)
                self._people_executor = None
            self._shutdown_executor()
            self._clear_runtime_state()
        self._stop_ws_client(client)
        if poll is not None and poll.is_alive() and poll is not threading.current_thread():
            poll.join(timeout=5)
        if p2p_poll is not None and p2p_poll.is_alive() and p2p_poll is not threading.current_thread():
            p2p_poll.join(timeout=5)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3)
            if thread.is_alive():
                try:
                    import lark_oapi.ws.client as ws_mod

                    loop = getattr(ws_mod, "loop", None)
                    if loop is not None and loop.is_running():
                        loop.call_soon_threadsafe(loop.stop)
                    thread.join(timeout=2)
                except Exception:
                    pass
                if thread.is_alive():
                    self._emit("飞书长连接线程未在超时内退出，已放弃等待")
        self._on_status("stopped")
        self._emit("飞书长连接已停止")

    def _clear_runtime_state(self) -> None:
        self._accept_after_ms = 0
        self._chat_accept_after.clear()
        self._thread_polled.clear()
        self._p2p_polled.clear()
        self._p2p_due.clear()
        self._group_polled.clear()
        with self._thread_lock:
            self._thread_active.clear()
            self._thread_next_poll.clear()
            self._thread_dormant.clear()
        with self._cache_lock:
            self._direct_name_due.clear()
            self._processed_messages.clear()
            self._happy_reactions.clear()
        with self._chat_locks_guard:
            self._chat_locks = {
                key: lock
                for key, lock in self._chat_locks.items()
                if lock.locked()
            }

    def _shutdown_executor(self) -> None:
        executor = self._executor
        self._executor = None
        if executor is None:
            return
        executor.shutdown(wait=False, cancel_futures=True)
