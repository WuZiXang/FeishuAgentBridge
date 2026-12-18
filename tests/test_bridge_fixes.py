import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import cursor_sdk

from bridge.config import AppConfig, write_text_atomic
from bridge.cursor.runtime import CursorRuntime, _wait_out_slow_model
from bridge.cursor.tools import _interaction_tools
from bridge.feishu.turn import TurnMixin, _Turn
from bridge.feishu.bot import FeishuBot
from bridge.feishu.rules import is_new_chat_command, parse_command
from bridge.feishu.topics import THREAD_POLL_LOOKBACK_MS
from bridge.store import SessionStore


class _Runtime:
    started = False

    def is_running(self, _chat_id: str) -> bool:
        return False


def _bot(tmp_path: Path) -> FeishuBot:
    config = AppConfig(
        workspace=tmp_path,
        enabled_backends=["cursor"],
        owner_open_ids=["ou_owner", "ou_user", "ou_a", "ou_me", "ou_peer"],
        allowed_chat_ids=["oc_1", "oc_a", "oc_b", "oc_group", "oc_new", "oc_old"],
    )
    bot = FeishuBot(config, SessionStore(tmp_path), _Runtime())
    bot._want_running = True
    return bot


def _sender_gate():
    from bridge.feishu.gate import TurnGate

    gate = TurnGate("oc_1")
    gate.chat_type = "p2p"
    gate.feishu_chat_id = "oc_1"
    gate.sender_open_id = "ou_owner"
    return gate


def _wait(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _no_new_chat(_text: str) -> bool:
    return False


def test_newchat_is_the_only_new_chat_command():
    assert is_new_chat_command("/newchat", "/newchat")
    assert is_new_chat_command("/NewChat", "/newchat")
    assert is_new_chat_command("/newchat", "")
    for old in ("/new", "new", "newchat", "/新对话", "新对话", "开启新对话", "/clear", "/reset", "清除历史", "重置对话"):
        assert not is_new_chat_command(old, "/newchat"), old
    assert not is_new_chat_command("/newchat 再看一下登录", "/newchat")
    assert parse_command("/newchat", is_new_chat=lambda raw: is_new_chat_command(raw, "/newchat")) == ("new", "")


def test_command_words_with_body_are_not_swallowed():
    assert parse_command("帮助 我看下这个报错", is_new_chat=_no_new_chat) is None
    assert parse_command("状态 机切换为什么卡住", is_new_chat=_no_new_chat) is None
    assert parse_command("停止 服务之后怎么恢复", is_new_chat=_no_new_chat) is None
    assert parse_command("帮助", is_new_chat=_no_new_chat) == ("help", "")
    assert parse_command("/状态", is_new_chat=_no_new_chat) == ("status", "")
    assert parse_command("/停止", is_new_chat=_no_new_chat) == ("stop", "")
    assert parse_command("/停止 当前任务", is_new_chat=_no_new_chat) == ("stop", "当前任务")
    assert parse_command("/stopall", is_new_chat=_no_new_chat) == ("stopall", "")
    assert parse_command("/STOPALL 别跑了", is_new_chat=_no_new_chat) == ("stopall", "别跑了")
    assert parse_command("/全部停止", is_new_chat=_no_new_chat) is None
    assert parse_command("全部停止", is_new_chat=_no_new_chat) is None
    assert parse_command("/计划 先看看登录", is_new_chat=_no_new_chat) is None
    assert parse_command("/执行", is_new_chat=_no_new_chat) is None
    assert parse_command("/提问 这个字段是什么", is_new_chat=_no_new_chat) is None


def test_bot_name_from_api_is_stripped_even_with_spaces():
    from bridge.feishu.rules import normalize_user_text, set_bot_name

    set_bot_name("同事丁的飞书 CLI")
    try:
        assert normalize_user_text("@同事丁的飞书 CLI 查一下登录") == "查一下登录"
        assert normalize_user_text("@_user_1 查一下登录") == "查一下登录"
    finally:
        set_bot_name("")
    assert normalize_user_text("@同事丁 查一下") == "查一下"


def test_lane_waits_through_reconnect_and_keeps_jobs(tmp_path: Path):
    bot = _bot(tmp_path)
    done: list[str] = []
    bot._process_message = lambda job: done.append(job["data"])
    bot._want_running = True
    bot._running = False
    bot._enqueue("oc_1", "m1", None, quiet=True)
    bot._enqueue("oc_1", "m2", None, quiet=True)
    time.sleep(0.3)
    assert done == []
    assert "oc_1" in bot._lane_alive
    bot._running = True
    assert _wait(lambda: done == ["m1", "m2"])
    assert _wait(lambda: "oc_1" not in bot._lane_alive)


def test_lane_exit_on_stop_lets_next_message_start_a_lane(tmp_path: Path):
    bot = _bot(tmp_path)
    done: list[str] = []
    gate = threading.Event()
    started = threading.Event()

    def process(job):
        started.set()
        gate.wait(5)
        done.append(job["data"])

    bot._process_message = process
    bot._want_running = True
    bot._running = True
    bot._enqueue("oc_1", "m1", None, quiet=True)
    assert started.wait(5)
    bot._enqueue("oc_1", "m2", None, quiet=True)
    bot._want_running = False
    bot._running = False
    gate.set()
    assert _wait(lambda: "oc_1" not in bot._lane_alive)
    assert done == ["m1"]
    assert not bot._queues.get("oc_1")

    bot._want_running = True
    bot._running = True
    bot._enqueue("oc_1", "m3", None, quiet=True)
    assert _wait(lambda: done == ["m1", "m3"])


def test_stopall_drops_queued_jobs_and_keeps_the_conversation(tmp_path: Path):
    bot = _bot(tmp_path)
    done: list[str] = []
    gate = threading.Event()
    started = threading.Event()
    cancelled: list[str] = []

    def process(job):
        started.set()
        gate.wait(5)
        done.append(job["data"])

    bot._process_message = process
    bot._want_running = True
    bot._running = True
    bot.runtime.is_running = lambda _chat_id: True
    bot.runtime.request_cancel = lambda chat_id, wait=True: cancelled.append(chat_id) or True
    replies: list[str] = []
    bot._reply = lambda _data, text, quote_user=False: replies.append(text) or ""
    bot._mark_status = lambda *_args, **_kwargs: None
    bot._enqueue("oc_1", "m1", None, quiet=True)
    assert started.wait(5)
    bot._enqueue("oc_1", "m2", None, quiet=True)
    bot._enqueue("oc_1", "m3", None, quiet=True)
    data = SimpleNamespace(event=SimpleNamespace(message=SimpleNamespace(chat_type="p2p")))
    bot._stop_all(data, "oc_1")
    gate.set()
    assert _wait(lambda: "oc_1" not in bot._lane_alive)
    assert done == ["m1"]
    assert not bot._queues.get("oc_1")
    assert cancelled == ["oc_1"]
    assert replies and "后面 2 条不再执行" in replies[-1]

    bot.runtime.is_running = lambda _chat_id: False
    bot._enqueue("oc_1", "m4", None, quiet=True)
    assert _wait(lambda: done == ["m1", "m4"])


class _ListResponse:
    def __init__(self, items):
        self.data = SimpleNamespace(items=items)
        self.code = 0
        self.msg = ""

    def success(self) -> bool:
        return True


def test_topic_poll_does_not_replay_after_cache_expiry(tmp_path: Path):
    bot = _bot(tmp_path)
    old = SimpleNamespace(
        message_id="om_old",
        create_time=str(int(time.time() * 1000) - 2 * 3600 * 1000),
        deleted=False,
        sender=SimpleNamespace(sender_type="user", id="ou_user"),
        chat_id="oc_group",
        msg_type="text",
        body=SimpleNamespace(content=json.dumps({"text": "@_user_1 帮我查"})),
        mentions=[],
        root_id="om_root",
        parent_id="",
        thread_id="omt_1",
        update_time=None,
    )
    root = SimpleNamespace(**{**vars(old), "message_id": "om_root", "root_id": ""})
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(list=lambda _req: _ListResponse([root, old]))))
    )
    seen: list[str] = []
    bot._on_message = lambda shim: seen.append(shim.event.message.message_id)
    bot._running = True
    bot._thread_conv["omt_1"] = "om_root"
    bot._conv_meta["om_root"] = {"chat_id": "oc_group", "chat_type": "group"}
    bot._thread_since["omt_1"] = int(old.create_time) - 1000

    bot._poll_threads_once()
    assert seen == ["om_old"]
    with bot._cache_lock:
        bot._processed_messages.clear()
    bot._poll_threads_once()
    assert seen == ["om_old"]


def test_poll_loop_survives_reconnect_gap(tmp_path: Path):
    bot = _bot(tmp_path)
    calls: list[bool] = []
    bot._poll_threads_once = lambda: calls.append(bot._running)
    bot._want_running = True
    bot._running = False
    original = FeishuBot._interruptible_sleep
    bot._interruptible_sleep = lambda _sec: original(bot, 0.01)
    thread = threading.Thread(target=bot._poll_loop, args=(bot._ws_generation,), daemon=True)
    thread.start()
    time.sleep(0.1)
    bot._running = True
    assert _wait(lambda: True in calls)
    assert thread.is_alive()
    bot._want_running = False
    bot._reconnect_wait.set()
    thread.join(2)
    assert not thread.is_alive()


def test_poll_restarts_when_generation_changes(tmp_path: Path):
    bot = _bot(tmp_path)
    stop_old = threading.Event()
    bot._poll_loop = lambda _generation: stop_old.wait(5)
    bot._want_running = True
    bot._start_topic_poll()
    first = bot._poll_thread
    bot._start_topic_poll()
    assert bot._poll_thread is first
    bot._ws_generation += 1
    bot._start_topic_poll()
    assert bot._poll_thread is not first
    assert bot._poll_generation == bot._ws_generation
    stop_old.set()
    bot._want_running = False
    bot._reconnect_wait.set()
    p2p = bot._p2p_poll_thread
    if p2p is not None:
        p2p.join(2)


def test_recent_topic_messages_keep_lookback(tmp_path: Path):
    bot = _bot(tmp_path)
    now = int(time.time() * 1000)
    recent = SimpleNamespace(
        message_id="om_recent",
        create_time=str(now - 1000),
        deleted=False,
        sender=SimpleNamespace(sender_type="app", id="ou_bot"),
        chat_id="oc_group",
        msg_type="text",
        body=SimpleNamespace(content="{}"),
        mentions=[],
    )
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(list=lambda _req: _ListResponse([recent]))))
    )
    bot._running = True
    bot._thread_conv["omt_1"] = "om_root"
    bot._conv_meta["om_root"] = {"chat_id": "oc_group", "chat_type": "group"}
    bot._conv_thread["om_root"] = "omt_1"
    bot._thread_since["omt_1"] = now - 10 * 60 * 1000
    bot._poll_threads_once()
    assert bot._thread_polled["omt_1"] <= int(time.time() * 1000) - THREAD_POLL_LOOKBACK_MS + 1000
    bot._forget_thread("om_root")
    assert "omt_1" not in bot._thread_polled

    bot._thread_polled["omt_2"] = now
    bot._thread_conv["omt_2"] = "om_root2"
    bot._conv_meta["om_root2"] = {"chat_id": "oc_group", "chat_type": "group"}
    bot._forget_threads_for_group("oc_group")
    assert "omt_2" not in bot._thread_polled
    bot._thread_polled["omt_3"] = now
    bot._clear_runtime_state()
    assert not bot._thread_polled


def test_write_text_atomic_falls_back_when_target_is_locked(tmp_path: Path, monkeypatch):
    from bridge import config

    target = tmp_path / "sessions.json"
    target.write_text("old", encoding="utf-8")

    def locked(_src, _dst):
        raise PermissionError("locked")

    monkeypatch.setattr(config.os, "replace", locked)
    monkeypatch.setattr(config.time, "sleep", lambda _sec: None)
    write_text_atomic(target, "new")
    assert target.read_text(encoding="utf-8") == "new"
    assert [item.name for item in tmp_path.iterdir()] == ["sessions.json"]


def test_session_store_save_round_trips(tmp_path: Path):
    store = SessionStore(tmp_path)
    store.upsert("oc_1", chat_type="p2p", last_prompt="你好")
    assert SessionStore(tmp_path).get("oc_1")["last_prompt"] == "你好"


def test_write_text_atomic_replaces_and_leaves_no_temp(tmp_path: Path):
    target = tmp_path / "sessions.json"
    target.write_text("old", encoding="utf-8")
    write_text_atomic(target, '{"a": 1}')
    assert target.read_text(encoding="utf-8") == '{"a": 1}'
    assert [item.name for item in tmp_path.iterdir()] == ["sessions.json"]


def test_mode_switch_closes_stale_cached_agent(monkeypatch):
    runtime = CursorRuntime(AppConfig())
    closed: list[str] = []
    runtime._live_agents["agent-1"] = SimpleNamespace(close=lambda: closed.append("old"))
    runtime._live_tools["agent-1"] = ("stale",)

    class FakeAgent:
        @staticmethod
        def resume(agent_id, _options, client=None):
            return SimpleNamespace(agent_id=agent_id, close=lambda: None)

    monkeypatch.setattr(cursor_sdk, "Agent", FakeAgent)
    monkeypatch.setattr(runtime, "_agent_options", lambda _workspace, **kwargs: {})
    runtime._open_agent(
        object(),
        Path("."),
        name=None,
        agent_id="agent-1",
        created=False,
        mode="agent",
        tools=None,
        custom_tools=None,
        servers={},
        model_id=None,
    )
    assert closed == ["old"]


def test_cursor_fast_overrides_model_params_for_supported_models(tmp_path):
    config = AppConfig(model_id="default", model_params={"context": "500k", "fast": "true"})
    runtime = CursorRuntime(config)
    model = cursor_sdk.SDKModel.from_json({
        "id": "custom",
        "displayName": "Custom",
        "parameters": [{"id": "fast", "values": [{"value": "true"}, {"value": "false"}]}],
    })
    runtime._client = SimpleNamespace(list_models=lambda **kwargs: [model])

    def params(options):
        return {param.id: param.value for param in options.model.params}

    assert params(runtime._send_options()) == {"context": "500k", "fast": "true"}
    assert params(runtime._agent_options(tmp_path, fast="false")) == {"context": "500k", "fast": "false"}
    assert params(runtime._send_options(fast="false")) == {"context": "500k", "fast": "false"}
    assert params(runtime._send_options(model_id="custom")) == {}

    config.cursor_fast = "true"
    assert params(runtime._send_options(model_id="custom")) == {"fast": "true"}
    assert params(runtime._send_options(model_id="custom", fast="false")) == {"fast": "false"}
    assert params(runtime._send_options(model_id="unsupported")) == {}
    assert config.model_params["fast"] == "true"


def test_get_chat_name_tool_calls_current_chat_only():
    seen = []

    def callback():
        seen.append("called")
        return "演示群"

    tools = _interaction_tools({"chat_name": callback})
    assert tools["get_chat_name"].execute({"chat_id": "oc_secret"}, None) == "演示群"
    assert seen == ["called"]
    missing = _interaction_tools({})
    assert "拿不到群名" in missing["get_chat_name"].execute({}, None)


def test_current_chat_name_skips_p2p_and_reads_group_name():
    assert TurnMixin._current_chat_name(SimpleNamespace(), "oc_1", "p2p") == "这是单聊，没有群名。"

    class _Response:
        def success(self):
            return True

        data = SimpleNamespace(name="  示例群聊  ")

    class _Chat:
        def get(self, _request):
            return _Response()

    class _Im:
        chat = _Chat()

    class _Client:
        im = SimpleNamespace(v1=_Im())

    holder = SimpleNamespace(_lark_client=_Client(), _api_lock=threading.Lock(), logs=[])
    holder._emit = holder.logs.append
    assert TurnMixin._current_chat_name(holder, "oc_1", "topic") == "示例群聊"


def test_slow_model_does_not_use_sdk_stream_read_timeout():
    transport = SimpleNamespace(stream_timeout=600.0, unary_timeout=60.0)
    client = SimpleNamespace(_transport=transport)
    _wait_out_slow_model(client)
    assert transport.stream_timeout is None
    assert transport.unary_timeout == 60.0


def test_cancel_after_terminal_status_is_quiet():
    logs: list[str] = []
    runtime = CursorRuntime(AppConfig(), log=logs.append)
    runtime._turn_seq["oc_1"] = 1
    runtime._cancel_seq["oc_1"] = 1

    def cancel():
        raise RuntimeError("Run 'r' is already in terminal status 'cancelled'")

    run = SimpleNamespace(supports=lambda _name: True, cancel=cancel)
    assert runtime._should_cancel("oc_1", run)
    assert logs == []


def _unknown_agent(agent_id: str):
    from cursor_sdk import CursorAgentError

    return CursorAgentError(f"Unknown agent: {agent_id}", code="not_found", is_retryable=False)


def test_unknown_agent_resumes_the_same_conversation(monkeypatch):
    runtime = CursorRuntime(AppConfig(), log=lambda _message: None)
    runtime._client = object()
    runtime._send_options = lambda **_kwargs: None
    runtime._agent_options = lambda _workspace, **_kwargs: {}
    runtime._remember_processes = lambda: None

    class _Run:
        def __init__(self, agent_id: str):
            self.agent_id = agent_id

        def supports(self, _name: str) -> bool:
            return False

        def messages(self):
            return []

        def wait(self):
            return SimpleNamespace(
                status="finished",
                result="接上了",
                agent_id=self.agent_id,
                id="run-1",
                duration_ms=1,
                usage=None,
            )

    sends: list[str] = []

    class _Handle:
        def __init__(self, agent_id: str):
            self.agent_id = agent_id

        def send(self, _message, _options):
            sends.append(self.agent_id)
            if len(sends) == 1:
                raise _unknown_agent(self.agent_id)
            return _Run(self.agent_id)

        def close(self):
            return None

    class _Agent:
        @staticmethod
        def resume(agent_id, _options, client=None):
            return _Handle(agent_id)

        @staticmethod
        def create(_options, client=None):
            raise AssertionError("同一条对话还在，不应该另开")

    stale = _Handle("agent-1")
    runtime._live_agents["agent-1"] = stale
    runtime._live_tools["agent-1"] = None
    monkeypatch.setattr(cursor_sdk, "Agent", _Agent)

    payload = runtime.send("继续", agent_id="agent-1", catalog_hint=False)

    assert sends == ["agent-1", "agent-1"]
    assert payload["ok"] is True
    assert payload["created"] is False
    assert payload["agent_id"] == "agent-1"
    assert payload["result"] == "接上了"


def test_unknown_agent_opens_a_new_conversation_when_resume_fails(monkeypatch):
    runtime = CursorRuntime(AppConfig(), log=lambda _message: None)
    runtime._client = object()
    runtime._send_options = lambda **_kwargs: None
    runtime._agent_options = lambda _workspace, **_kwargs: {}
    runtime._remember_processes = lambda: None

    class _Run:
        agent_id = "agent-new"

        def supports(self, _name: str) -> bool:
            return False

        def messages(self):
            return []

        def wait(self):
            return SimpleNamespace(
                status="finished",
                result="新对话",
                agent_id="agent-new",
                id="run-2",
                duration_ms=1,
                usage=None,
            )

    class _Handle:
        def __init__(self, agent_id: str, *, fail: bool):
            self.agent_id = agent_id
            self._fail = fail

        def send(self, _message, _options):
            if self._fail:
                raise _unknown_agent(self.agent_id)
            return _Run()

        def close(self):
            return None

    class _Agent:
        @staticmethod
        def resume(_agent_id, _options, client=None):
            raise RuntimeError("agent not found")

        @staticmethod
        def create(_options, client=None):
            return _Handle("agent-new", fail=False)

    runtime._live_agents["agent-old"] = _Handle("agent-old", fail=True)
    runtime._live_tools["agent-old"] = None
    monkeypatch.setattr(cursor_sdk, "Agent", _Agent)

    payload = runtime.send("继续", agent_id="agent-old", catalog_hint=False)

    assert payload["created"] is True
    assert payload["agent_id"] == "agent-new"
    assert payload["result"] == "新对话"


def test_unknown_agent_does_not_retry_forever(monkeypatch):
    runtime = CursorRuntime(AppConfig(), log=lambda _message: None)
    runtime._client = object()
    runtime._send_options = lambda **_kwargs: None
    runtime._agent_options = lambda _workspace, **_kwargs: {}
    runtime._remember_processes = lambda: None
    sends: list[str] = []

    class _Handle:
        def __init__(self, agent_id: str):
            self.agent_id = agent_id

        def send(self, _message, _options):
            sends.append(self.agent_id)
            raise _unknown_agent(self.agent_id)

        def close(self):
            return None

    class _Agent:
        @staticmethod
        def resume(agent_id, _options, client=None):
            return _Handle(agent_id)

        @staticmethod
        def create(_options, client=None):
            raise AssertionError("第二次仍失败时直接报错，不再另开")

    runtime._live_agents["agent-1"] = _Handle("agent-1")
    runtime._live_tools["agent-1"] = None
    monkeypatch.setattr(cursor_sdk, "Agent", _Agent)

    try:
        runtime.send("继续", agent_id="agent-1", catalog_hint=False)
    except RuntimeError as exc:
        assert "Unknown agent" in str(exc)
    else:
        raise AssertionError("第二次仍不认这个对话时应该失败")
    assert sends == ["agent-1", "agent-1"]


def test_resume_failure_keeps_read_only_tools(monkeypatch):
    runtime = CursorRuntime(AppConfig())
    created: list[object] = []

    class FakeAgent:
        @staticmethod
        def resume(_agent_id, _options, client=None):
            raise RuntimeError("agent not found")

        @staticmethod
        def create(options, client=None):
            created.append(options["tools"])
            return SimpleNamespace(agent_id="agent-new", close=lambda: None)

    monkeypatch.setattr(cursor_sdk, "Agent", FakeAgent)
    monkeypatch.setattr(
        runtime,
        "_agent_options",
        lambda _workspace, **kwargs: {"tools": kwargs.get("tools")},
    )
    tools = ["read", "grep"]
    _agent, agent_id, was_created = runtime._open_agent(
        object(),
        Path("."),
        name=None,
        agent_id="agent-old",
        created=False,
        mode="ask",
        tools=tools,
        custom_tools=None,
        servers={},
        model_id=None,
    )
    assert agent_id == "agent-new"
    assert was_created
    assert created == [tools]


def _card_stop(chat_id: str, message_id: str):
    return SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(value={"k": "stop", "c": chat_id}),
            operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id=message_id, open_chat_id=chat_id),
        )
    )


def test_old_stop_button_no_longer_cancels_the_turn(tmp_path: Path):
    """改造前发出的进度卡片上还有停止按钮。点了只提示改用 /stop，不取消，也不改卡片。"""
    bot = _bot(tmp_path)
    calls: list[tuple[str, bool]] = []
    marked: list[tuple] = []
    bot._request_stop = lambda chat_id, wait=True: calls.append((chat_id, wait)) or True
    bot._defer_card = lambda work: work()
    bot._mark_status = lambda *args, **kwargs: marked.append(args)
    bot._status_ids["oc_1"] = "om_new"
    for clicked in ("om_old", "om_new"):
        response = bot._on_card(_card_stop("oc_1", clicked))
        assert response.toast.content == "卡片上的停止已取消，请发送 /stop"
        assert response.card is None
    assert calls == []
    assert marked == []


def test_user_stop_updates_the_card_and_sends_nothing(tmp_path: Path):
    bot = _bot(tmp_path)
    sent: list[str] = []
    marked: list[tuple] = []
    flushed: list[bool] = []
    bot._deliver_text = lambda *_args, **_kwargs: sent.append("sent") or True
    bot._mark_status = lambda chat_id, text, running, **_kwargs: marked.append((chat_id, text, running))
    bot._status_ids["oc_1"] = "om_status"
    data = SimpleNamespace(
        event=SimpleNamespace(message=SimpleNamespace(chat_id="oc_1", message_id="om_user", create_time=None))
    )
    turn = _Turn(
        data=data,
        chat_id="oc_1",
        chat_type="p2p",
        message_id="om_user",
        job_gen=None,
        queued=False,
        replay=False,
        text="停一下",
        started=time.monotonic(),
        flush_outbox=lambda: flushed.append(True),
    )
    bot._finish_turn(turn, {"status": "cancelled", "result": "还没做完的内容", "ok": False})
    assert sent == []
    assert flushed == []
    assert marked == [("oc_1", "这一轮已停止，对话还在。直接留言会接着这个对话继续。", False)]
    assert bot._card_epoch["oc_1"] == 1

    bot._finish_turn(
        turn,
        {"status": "cancelled", "result": "超时前的内容", "ok": False, "timed_out": "这一轮超过 30 分钟"},
    )
    assert sent == ["sent"]
    assert flushed == [True]


def test_stop_before_model_output_stays_pending_for_the_next_quote(tmp_path: Path):
    from bridge.feishu.media.parse import Attachment
    from bridge.feishu.turn import should_commit_delivery

    bot = _bot(tmp_path)
    bot.store.upsert("oc_1", chat_type="p2p", agent_id="agent-1", feishu_chat_id="oc_c1")
    bot._hold_messages("oc_1", ["om_resume"])
    bot._mark_status = lambda *_args, **_kwargs: None
    bot._status_ids["oc_1"] = "om_status"
    data = SimpleNamespace(
        event=SimpleNamespace(message=SimpleNamespace(chat_id="oc_1", message_id="om_resume", create_time=None))
    )
    turn = _Turn(
        data=data,
        chat_id="oc_1",
        chat_type="p2p",
        message_id="om_resume",
        job_gen=None,
        queued=False,
        replay=False,
        text="根据这份文档",
        started=time.monotonic(),
        flush_outbox=lambda: None,
    )
    unread = {"status": "cancelled", "result": "Cursor 运行结束，状态: cancelled", "ok": False, "saw_output": False}
    assert should_commit_delivery(unread) is False
    assert should_commit_delivery({"status": "finished", "result": "", "ok": True, "saw_output": False}) is True
    bot._finish_turn(turn, unread)
    session = bot.store.get("oc_1")
    assert session["delivered_message_ids"] == ["om_status"]
    assert session["pending_message_ids"] == ["om_resume"]
    assert turn.committed is False

    bot._hold_messages("oc_1", ["om_resume"])
    read = {"status": "cancelled", "result": "已经看到文档", "ok": False, "saw_output": True}
    turn.parsed = SimpleNamespace(
        attachments=[Attachment(kind="file", key="file_key", name="document.pdf", error="下载失败")]
    )
    assert should_commit_delivery(read, turn.parsed) is False
    bot._finish_turn(turn, read)
    session = bot.store.get("oc_1")
    assert "om_resume" not in session["delivered_message_ids"]
    assert session["pending_message_ids"] == ["om_resume"]

    turn.parsed = SimpleNamespace(
        attachments=[Attachment(kind="file", key="file_key", name="document.pdf", local_path="./in/a.pdf")]
    )
    assert should_commit_delivery(read, turn.parsed) is True
    bot._hold_messages("oc_1", ["om_resume"])
    bot._finish_turn(turn, read)
    session = bot.store.get("oc_1")
    assert session["delivered_message_ids"] == ["om_resume", "om_status"]
    assert session["pending_message_ids"] == []


def test_unread_message_survives_agent_switch_and_card_stays_delivered(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.store.upsert("oc_1", chat_type="p2p", agent_id="agent-1", feishu_chat_id="oc_c1")
    bot.store.stage_outbound_message("oc_1", "om_card")
    bot.store.mark_inflight_messages("oc_1", ["om_resume"])
    bot._hold_messages("oc_1", ["om_resume"])
    bot._mark_status = lambda *_args, **_kwargs: None
    bot._pending_new_topic["oc_1"] = "om_root"
    spawned: list[str] = []
    bot._spawn_topic_from_group = lambda *_args, **_kwargs: spawned.append("spawned")
    data = SimpleNamespace(
        event=SimpleNamespace(message=SimpleNamespace(chat_id="oc_1", message_id="om_resume", create_time=None))
    )
    turn = _Turn(
        data=data,
        chat_id="oc_1",
        chat_type="p2p",
        message_id="om_resume",
        job_gen=None,
        queued=False,
        replay=False,
        text="根据这份文档",
        started=time.monotonic(),
        flush_outbox=lambda: None,
        agent_id="agent-1",
    )
    bot._finish_turn(
        turn,
        {
            "status": "cancelled",
            "result": "Cursor 运行结束，状态: cancelled",
            "ok": False,
            "saw_output": False,
        },
    )
    session = bot.store.get("oc_1")
    assert spawned == ["spawned"]
    assert session["pending_message_ids"] == []
    assert session["inflight_message_ids"] == []
    assert session["delivered_message_ids"] == ["om_resume", "om_card"]
    bot.store.requeue_inflight_messages("oc_1")
    assert bot.store.get("oc_1")["pending_message_ids"] == []

    bot._pending_new_topic.pop("oc_1", None)
    bot._hold_messages("oc_1", ["om_next"])
    bot.store.stage_outbound_message("oc_1", "om_card2")
    bot._finish_turn(
        turn,
        {
            "status": "cancelled",
            "result": "Cursor 运行结束，状态: cancelled",
            "ok": False,
            "saw_output": False,
            "created": True,
            "agent_id": "agent-2",
        },
    )
    session = bot.store.get("oc_1")
    assert session["pending_message_ids"] == ["om_next"]
    assert session["delivered_message_ids"] == ["om_card2"]


def _held_turn(message_id: str, *, job_gen=None) -> _Turn:
    data = SimpleNamespace(
        event=SimpleNamespace(message=SimpleNamespace(chat_id="oc_1", message_id=message_id, create_time=None))
    )
    return _Turn(
        data=data,
        chat_id="oc_1",
        chat_type="p2p",
        message_id=message_id,
        job_gen=job_gen,
        queued=False,
        replay=False,
        started=time.monotonic(),
        flush_outbox=lambda: None,
    )


def test_aborted_turn_returns_the_text_and_keeps_the_card_delivered(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.store.upsert("oc_1", chat_type="p2p", agent_id="agent-1", feishu_chat_id="oc_c1")
    bot._hold_messages("oc_1", ["om_resume"])
    bot.store.stage_outbound_message("oc_1", "om_card")
    bot._restore_turn_messages(_held_turn("om_resume"))
    session = bot.store.get("oc_1")
    assert session["pending_message_ids"] == ["om_resume"]
    assert session["delivered_message_ids"] == ["om_card"]
    bot.store.clear_delivered_messages("oc_1", keep_pending=True)
    session = bot.store.get("oc_1")
    assert session["pending_message_ids"] == ["om_resume"]
    assert session["delivered_message_ids"] == []


def test_turn_retired_by_new_chat_does_not_leak_into_the_next_one(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._mark_status = lambda *_args, **_kwargs: None
    bot._deliver_text = lambda *_args, **_kwargs: True
    bot.store.upsert("oc_1", chat_type="p2p", agent_id="agent-old", feishu_chat_id="oc_c1")
    bot._gen["oc_1"] = 0
    bot._hold_messages("oc_1", ["om_old"])
    old = _held_turn("om_old", job_gen=0)
    bot._gen["oc_1"] = 1
    bot.store.remove("oc_1")
    bot._finish_turn(old, {"status": "cancelled", "result": "", "ok": False})
    assert "oc_1" not in bot._held_message_ids

    bot._hold_messages("oc_1", ["om_aborted"])
    bot._restore_turn_messages(_held_turn("om_aborted", job_gen=0))
    bot.store.upsert("oc_1", chat_type="p2p", agent_id="agent-new", feishu_chat_id="oc_c1")
    bot._hold_messages("oc_1", ["om_new"])
    bot._finish_turn(_held_turn("om_new", job_gen=1), {"status": "finished", "result": "好", "ok": True})
    session = bot.store.get("oc_1")
    assert session["delivered_message_ids"] == ["om_new"]
    assert session["pending_message_ids"] == []


def test_later_finish_writes_the_progress_card_and_sends_nothing(tmp_path: Path):

    bot = _bot(tmp_path)
    sent: list[str] = []
    marked: list[tuple] = []
    bot._deliver_text = lambda *_args, **_kwargs: sent.append("sent") or True
    bot._mark_status = lambda chat_id, text, running, **kwargs: marked.append(
        (text, kwargs.get("subtitle"), running)
    ) or True
    bot._status_ids["oc_1"] = "om_status"
    gate = _sender_gate()
    gate._result = {"outcome": "later", "reason": "用户选择我再想想"}
    gate.form_answered_at = time.monotonic() - 90
    data = SimpleNamespace(
        event=SimpleNamespace(message=SimpleNamespace(chat_id="oc_1", message_id="om_user", create_time=None)),
        _received_mono=time.monotonic() - 90,
    )
    turn = _Turn(
        data=data,
        chat_id="oc_1",
        chat_type="p2p",
        message_id="om_user",
        job_gen=None,
        queued=False,
        replay=False,
        text="换一张",
        started=time.monotonic() - 90,
        flush_outbox=lambda: None,
        gate=gate,
    )
    bot._finish_turn(turn, {"ok": True, "status": "finished", "result": "先不配。"})
    assert sent == []
    assert marked == [("先不配。", "已暂缓", False)]

    marked.clear()
    bot._finish_turn(turn, {"ok": True, "status": "finished", "result": "  "})
    assert sent == []
    assert marked == [("已暂缓。", "已暂缓", False)]


def test_later_stop_and_missing_card_keep_the_old_exits(tmp_path: Path):

    bot = _bot(tmp_path)
    sent: list[str] = []
    marked: list[tuple] = []
    bot._deliver_text = lambda *_args, **_kwargs: sent.append("sent") or True
    bot._mark_status = lambda chat_id, text, running, **kwargs: marked.append((text, kwargs.get("subtitle"))) or True
    bot._status_ids["oc_1"] = "om_status"
    gate = _sender_gate()
    gate._result = {"outcome": "later"}
    data = SimpleNamespace(
        event=SimpleNamespace(message=SimpleNamespace(chat_id="oc_1", message_id="om_user", create_time=None))
    )
    turn = _Turn(
        data=data,
        chat_id="oc_1",
        chat_type="p2p",
        message_id="om_user",
        job_gen=None,
        queued=False,
        replay=False,
        text="停",
        started=time.monotonic(),
        flush_outbox=lambda: None,
        gate=gate,
    )
    bot._finish_turn(turn, {"ok": False, "status": "cancelled", "result": "先不配。"})
    assert sent == []
    assert marked[-1][1] == "已停止"

    marked.clear()
    sent.clear()
    bot._status_ids.pop("oc_1", None)
    bot._mark_status = lambda chat_id, text, running, **kwargs: marked.append((text, kwargs.get("subtitle"))) or False
    bot._finish_turn(turn, {"ok": True, "status": "finished", "result": "先不配。这张没写入。"})
    assert sent == ["sent"]


def test_form_answer_resets_the_notify_clock():
    from bridge.feishu.gate import TurnGate
    from bridge.feishu.turn import notify_wait_seconds

    now = 1_000.0
    assert notify_wait_seconds(form_answered_at=now - 20, now=now, received_mono=0, turn_seconds=90) == 20
    assert notify_wait_seconds(form_answered_at=None, now=now, received_mono=None, turn_seconds=40) == 40

    gate = _sender_gate()
    gate._begin("ask", _ask_spec())
    assert gate.submit_form({"q0": "甲"})
    first = gate.form_answered_at
    assert first is not None
    gate._begin("ask", _ask_spec())
    assert gate.form_answered_at == first
    assert gate.submit_text("乙")
    assert gate.form_answered_at is not None
    assert gate.form_answered_at >= first

    plan = TurnGate("c2")
    plan._begin("plan", {"name": "计划"})
    assert plan.submit_text("接受") == "done"
    assert plan.form_answered_at is None


def test_card_stop_does_not_wait_for_cursor_cancel():
    runtime = CursorRuntime(AppConfig())
    started = threading.Event()
    release = threading.Event()

    class _Run:
        status = "running"

        def supports(self, _name: str) -> bool:
            return True

        def cancel(self) -> None:
            started.set()
            release.wait(2)

    runtime._turn_open.add("oc_1")
    runtime._turn_seq["oc_1"] = 1
    runtime._runs["oc_1"] = _Run()
    began = time.monotonic()
    assert runtime.request_cancel("oc_1", wait=False) is True
    assert time.monotonic() - began < 0.5
    assert runtime._cancel_seq["oc_1"] == 1
    assert started.wait(1)
    release.set()


def test_card_callback_error_still_returns_http_200(monkeypatch):
    import asyncio
    import base64

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    import bridge.feishu.ack_queue as ack
    from bridge.feishu.connection import patch_lark_card_callback

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    patch_lark_card_callback()

    class _Handler:
        def _do_without_validation(self, _payload: bytes):
            raise RuntimeError("boom")

    written: list[bytes] = []

    class _Client:
        _event_handler = _Handler()

        def _fmt_log(self, fmt: str, *args: object) -> str:
            return fmt.format(*args)

        async def _write_message(self, data: bytes) -> None:
            written.append(data)

    frame = Frame()
    for key, value in (
        ("message_id", "m1"),
        ("trace_id", "t1"),
        ("sum", "1"),
        ("seq", "0"),
        ("type", "card"),
    ):
        header = frame.headers.add()
        header.key = key
        header.value = value
    frame.payload = b"{}"
    frame.SeqID = 1
    frame.LogID = 1
    frame.service = 1
    frame.method = 1
    asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame))
    out = Frame()
    out.ParseFromString(written[0])
    body = json.loads(out.payload.decode())
    assert body["code"] == 200
    inner = json.loads(base64.b64decode(body["data"]))
    assert inner["toast"]["content"] == "没记下，请再点一次"
    assert ack._release.wait(1)


def test_card_click_in_an_event_frame_gets_the_ack_guard(monkeypatch):
    """飞书把卡片点击装在 event 帧里下发。这种帧也要先回执、再改卡片，否则客户端报 200671。"""
    import asyncio

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    import bridge.feishu.ack_queue as ack
    from bridge.feishu.connection import _is_card_action, patch_lark_card_callback

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    patch_lark_card_callback()
    order: list[str] = []
    seen: dict[str, bool] = {}
    done = threading.Event()

    def patch_card() -> None:
        order.append("patch")
        done.set()

    class _Handler:
        def _do_without_validation(self, _payload: bytes):
            seen["on_ack_thread"] = ack.on_ack_thread()
            seen["deferred"] = ack.defer_card_update(patch_card)
            return None

    reports: list[str] = []

    class _Client:
        _event_handler = _Handler()
        _report_card_error = staticmethod(reports.append)

        def _fmt_log(self, fmt: str, *args: object) -> str:
            return fmt.format(*args)

        async def _write_message(self, _data: bytes) -> None:
            order.append("ack")

    def frame_for(payload: bytes) -> Frame:
        frame = Frame()
        for key, value in (("message_id", "m1"), ("trace_id", "t1"), ("sum", "1"), ("seq", "0"), ("type", "event")):
            header = frame.headers.add()
            header.key = key
            header.value = value
        frame.payload = payload
        frame.SeqID = 1
        frame.LogID = 1
        frame.service = 1
        frame.method = 1
        return frame

    click = json.dumps({"header": {"event_type": "card.action.trigger"}, "event": {"action": {"value": {"k": "ask"}}}})
    message = json.dumps({"header": {"event_type": "im.message.receive_v1"}, "event": {"text": "card.action.trigger"}})
    assert _is_card_action(click.encode())
    assert not _is_card_action(message.encode())
    assert not _is_card_action(b"")

    asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame_for(click.encode())))
    assert seen == {"on_ack_thread": True, "deferred": True}
    assert done.wait(2)
    assert order == ["ack", "patch"]
    assert any(line.startswith("卡片回执") for line in reports)

    # 普通消息不占回执保护，改卡片的活也排不进来。
    seen.clear()
    reports.clear()
    asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame_for(message.encode())))
    assert seen == {"on_ack_thread": False, "deferred": False}
    assert not any(line.startswith("卡片回执") for line in reports)
    assert ack._release.wait(1)


def test_card_update_starts_after_the_ack_is_written(monkeypatch):
    import asyncio

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    import bridge.feishu.ack_queue as ack
    from bridge.feishu.ack_queue import defer_card_update
    from bridge.feishu.connection import patch_lark_card_callback

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.2)
    patch_lark_card_callback()
    order: list[str] = []
    written_at: list[float] = []
    updated_at: list[float] = []
    done = threading.Event()

    class _Handler:
        def _do_without_validation(self, _payload: bytes):
            def work() -> None:
                updated_at.append(time.monotonic())
                order.append("update")
                done.set()

            assert defer_card_update(work) is True
            order.append("handler")
            return None

    written: list[bytes] = []

    class _Client:
        _event_handler = _Handler()

        def _fmt_log(self, fmt: str, *args: object) -> str:
            return fmt.format(*args)

        async def _write_message(self, data: bytes) -> None:
            assert order == ["handler"]
            order.append("write")
            written_at.append(time.monotonic())
            written.append(data)

    frame = Frame()
    for key, value in (
        ("message_id", "m2"),
        ("trace_id", "t2"),
        ("sum", "1"),
        ("seq", "0"),
        ("type", "card"),
    ):
        header = frame.headers.add()
        header.key = key
        header.value = value
    frame.payload = b"{}"
    frame.SeqID = 2
    frame.LogID = 2
    frame.service = 1
    frame.method = 1
    asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame))
    assert done.wait(2)
    assert order == ["handler", "write", "update"]
    assert written
    assert updated_at[0] - written_at[0] >= 0.15


def test_card_patch_waits_until_the_click_ack_settles(tmp_path: Path, monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.2)
    bot = _bot(tmp_path)
    calls: list[float] = []

    class _Resp:
        def success(self) -> bool:
            return True

    class _Message:
        def patch(self, _request: object) -> _Resp:
            calls.append(time.monotonic())
            return _Resp()

    bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=_Message())))
    gen = ack.begin_card_ack()
    started = threading.Event()

    def run() -> None:
        started.set()
        bot._patch_card("om", {"schema": "2.0"})

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert started.wait(1)
        time.sleep(0.05)
        assert calls == []
        released = time.monotonic()
        ack.finish_card_ack(gen, [])
        assert time.monotonic() - released < 0.15
        thread.join(2)
        assert calls
        assert calls[0] >= released
    finally:
        ack._release.set()
        thread.join(1)


def test_waiting_card_stays_behind_the_click_ack(tmp_path: Path, monkeypatch):
    import bridge.feishu.ack_queue as ack
    from bridge.feishu.gate import SubmittedForm

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.2)
    bot = _bot(tmp_path)
    called = threading.Event()
    bot._patch_card = lambda *_args, **_kwargs: called.set()
    form = SubmittedForm("om", _ask_spec(), {"outcome": "answered", "answers": []})
    gen = ack.begin_card_ack()
    thread = threading.Thread(target=lambda: bot._show_waiting_form(form))
    thread.start()
    try:
        time.sleep(0.05)
        assert not called.is_set()
        ack.finish_card_ack(gen, [])
        assert called.wait(2)
        thread.join(1)
    finally:
        ack._release.set()
        thread.join(1)


def test_older_click_does_not_release_a_newer_ack(monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.05)
    first = ack.begin_card_ack()
    second = ack.begin_card_ack()
    entered = threading.Event()
    released = threading.Event()

    def waiter() -> None:
        entered.set()
        ack.wait_card_ack()
        released.set()

    thread = threading.Thread(target=waiter)
    thread.start()
    ran: list[str] = []
    try:
        assert entered.wait(1)
        ack.finish_card_ack(first, [lambda: ran.append("old")])
        time.sleep(0.25)
        assert not released.is_set()
        assert ran == []
        ack.finish_card_ack(second, [lambda: ran.append("new")])
        assert released.wait(1)
        assert _wait(lambda: sorted(ran) == ["new", "old"])
    finally:
        ack._release.set()
        thread.join(1)


def test_click_thread_does_not_wait_on_its_own_ack(monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    token = ack.mark_ack_thread()
    gen = ack.begin_card_ack()
    try:
        began = time.monotonic()
        ack.wait_card_ack()
        assert time.monotonic() - began < 0.3
        assert not ack._release.is_set()
    finally:
        ack.unmark_ack_thread(token)
        ack.finish_card_ack(gen, [])
        assert ack._release.wait(1)


def _patch_client(bot, patch):
    bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=patch)))


def test_click_ack_waits_for_the_patch_already_on_the_wire(tmp_path: Path, monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    bot = _bot(tmp_path)
    entered = threading.Event()
    release_http = threading.Event()
    calls: list[str] = []

    class _Resp:
        def success(self) -> bool:
            return True

    class _Message:
        def patch(self, _request: object) -> _Resp:
            entered.set()
            assert release_http.wait(2)
            calls.append("patch")
            return _Resp()

    _patch_client(bot, _Message())
    thread = threading.Thread(target=lambda: bot._patch_post("om", "进度", chat_id="oc_1", running=True))
    thread.start()
    gen = 0
    try:
        assert entered.wait(1)
        gen = ack.begin_card_ack()
        assert not ack.wait_card_updates_idle(0.2)
        assert calls == []
        release_http.set()
        assert ack.wait_card_updates_idle(1)
        assert calls == ["patch"]
    finally:
        release_http.set()
        if gen:
            ack.finish_card_ack(gen, [])
        else:
            ack._release.set()
        thread.join(2)


def test_patch_waiting_for_http_does_not_leave_during_the_click(tmp_path: Path, monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    bot = _bot(tmp_path)
    calls: list[str] = []
    held = threading.Event()
    release_lock = threading.Event()

    class _Resp:
        def success(self) -> bool:
            return True

    class _Message:
        def patch(self, _request: object) -> _Resp:
            calls.append("patch")
            return _Resp()

    _patch_client(bot, _Message())

    def hold() -> None:
        with bot._http_lock:
            held.set()
            release_lock.wait(2)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(1)
    thread = threading.Thread(target=lambda: bot._patch_card("om", {"schema": "2.0"}))
    thread.start()
    gen = 0
    try:
        assert _wait(lambda: ack._committed > 0)
        gen = ack.begin_card_ack()
        release_lock.set()
        assert ack.wait_card_updates_idle(1)
        assert calls == []
        ack.finish_card_ack(gen, [])
        gen = 0
        thread.join(2)
        assert calls == ["patch"]
    finally:
        release_lock.set()
        if gen:
            ack.finish_card_ack(gen, [])
        else:
            ack._release.set()
        holder.join(1)
        thread.join(1)


def test_card_ack_write_does_not_wait_for_an_inflight_update(monkeypatch):
    import asyncio

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    import bridge.feishu.ack_queue as ack
    from bridge.feishu.connection import patch_lark_card_callback

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    patch_lark_card_callback()
    wrote = threading.Event()
    release_hold = threading.Event()

    class _Handler:
        def _do_without_validation(self, _payload: bytes):
            return None

    class _Client:
        _event_handler = _Handler()

        def _fmt_log(self, fmt: str, *args: object) -> str:
            return fmt.format(*args)

        async def _write_message(self, _data: bytes) -> None:
            wrote.set()

    def hold() -> None:
        assert ack.reserve_card_update()
        release_hold.wait(2)
        ack.finish_card_update()

    holder = threading.Thread(target=hold)
    holder.start()

    def run_frame() -> None:
        frame = Frame()
        for key, value in (
            ("message_id", "m3"),
            ("trace_id", "t3"),
            ("sum", "1"),
            ("seq", "0"),
            ("type", "card"),
        ):
            header = frame.headers.add()
            header.key = key
            header.value = value
        frame.payload = b"{}"
        frame.SeqID = 3
        frame.LogID = 3
        frame.service = 1
        frame.method = 1
        asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame))

    frame_thread = threading.Thread(target=run_frame)
    try:
        assert _wait(lambda: ack._committed > 0)
        frame_thread.start()
        assert wrote.wait(1)
        assert not release_hold.is_set()
        release_hold.set()
    finally:
        release_hold.set()
        holder.join(1)
        if frame_thread.ident is not None:
            frame_thread.join(1)
        ack._release.set()


def test_fresh_card_patch_waits_out_the_settle_window(monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "CARD_SETTLE_SEC", 0.2)
    ack.note_card_sent("om_fresh")
    started = time.monotonic()
    ack.wait_card_settled("om_fresh")
    assert time.monotonic() - started >= 0.15
    ack.wait_card_settled("om_fresh")
    assert time.monotonic() - started < 0.5


def test_card_ack_waits_for_http_already_on_the_wire(monkeypatch):
    import asyncio

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    import bridge.feishu.ack_queue as ack
    from bridge.feishu.connection import patch_lark_card_callback

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    monkeypatch.setattr(ack, "ACK_HTTP_SEC", 1.0)
    patch_lark_card_callback()
    wrote = threading.Event()
    release_http = threading.Event()

    class _Handler:
        def _do_without_validation(self, _payload: bytes):
            return None

    class _Client:
        _event_handler = _Handler()

        def _fmt_log(self, fmt: str, *args: object) -> str:
            return fmt.format(*args)

        async def _write_message(self, _data: bytes) -> None:
            wrote.set()

    ack.begin_card_http()

    def run_frame() -> None:
        frame = Frame()
        for key, value in (
            ("message_id", "m4"),
            ("trace_id", "t4"),
            ("sum", "1"),
            ("seq", "0"),
            ("type", "card"),
        ):
            header = frame.headers.add()
            header.key = key
            header.value = value
        frame.payload = b"{}"
        frame.SeqID = 4
        frame.LogID = 4
        frame.service = 1
        frame.method = 1
        asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame))

    frame_thread = threading.Thread(target=run_frame)
    try:
        frame_thread.start()
        time.sleep(0.05)
        assert not wrote.is_set()
        ack.end_card_http()
        release_http.set()
        assert wrote.wait(1)
    finally:
        if ack._on_wire:
            ack.end_card_http()
        release_http.set()
        frame_thread.join(1)
        ack._release.set()


def test_card_ack_log_records_inflight_card_without_form_text(monkeypatch):
    import asyncio

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    import bridge.feishu.ack_queue as ack
    from bridge.feishu.connection import (
        _callback_created_ms,
        format_card_ack_line,
        patch_lark_card_callback,
    )

    assert _callback_created_ms(b"{}") is None
    created = int(time.time() * 1000) - 80
    assert _callback_created_ms(json.dumps({"header": {"create_time": str(created)}}).encode()) == created
    sample = format_card_ack_line(
        age_at_start=80,
        age_at_write=900,
        callback_ms=4,
        wait_ms=800,
        write_ms=12,
        inflight=["om_progress"],
        overlapped=True,
        brief="动作=ask 表单=是 卡片=om_ask",
        code=200,
    )
    assert "开始已过=80ms" in sample
    assert "写出已过=900ms" in sample
    assert "overlapped=是" in sample
    assert "网上=1 om_progress" in sample

    monkeypatch.setattr(ack, "ACK_HTTP_SEC", 0.05)
    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.0)
    patch_lark_card_callback()
    lines: list[str] = []

    class _Handler:
        def _do_without_validation(self, _payload: bytes):
            return None

    class _Client:
        _event_handler = _Handler()

        def _fmt_log(self, fmt: str, *args: object) -> str:
            return fmt.format(*args)

        def _report_card_error(self, text: str) -> None:
            lines.append(text)

        async def _write_message(self, _data: bytes) -> None:
            return None

    body = {
        "header": {"create_time": str(int(time.time() * 1000) - 30)},
        "event": {
            "action": {
                "value": {"t": "tok", "k": "ask"},
                "form_value": {"q0": "secret-answer"},
            },
            "context": {"open_message_id": "om_ask"},
        },
    }
    http_token = ack.begin_card_http("om_progress")

    def run_frame() -> None:
        frame = Frame()
        for key, value in (
            ("message_id", "m-log"),
            ("trace_id", "t-log"),
            ("sum", "1"),
            ("seq", "0"),
            ("type", "card"),
        ):
            header = frame.headers.add()
            header.key = key
            header.value = value
        frame.payload = json.dumps(body).encode()
        frame.SeqID = 9
        frame.LogID = 9
        frame.service = 1
        frame.method = 1
        asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame))

    frame_thread = threading.Thread(target=run_frame)
    try:
        frame_thread.start()
        assert _wait(lambda: any(line.startswith("卡片回执") for line in lines), timeout=2)
        line = next(item for item in lines if item.startswith("卡片回执"))
        assert "secret-answer" not in line
        assert "动作=ask" in line
        assert "表单=是" in line
        assert "卡片=om_ask" in line
        assert "网上=1 om_progress" in line
        assert "overlapped=是" in line
        assert "code=200" in line
        assert "开始已过=" in line and "开始已过=-ms" not in line
    finally:
        ack.end_card_http(http_token)
        frame_thread.join(2)
        ack._release.set()


def test_slow_patch_defers_the_click_update_until_after_quiet(monkeypatch):
    import asyncio

    import lark_oapi.ws.client as ws_mod
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    import bridge.feishu.ack_queue as ack
    from bridge.feishu.ack_queue import defer_card_update
    from bridge.feishu.connection import patch_lark_card_callback

    monkeypatch.setattr(ack, "ACK_HTTP_SEC", 0.15)
    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.15)
    patch_lark_card_callback()
    wrote = threading.Event()
    updated = threading.Event()
    written_at: list[float] = []
    http_ended_at: list[float] = []
    updated_at: list[float] = []

    class _Handler:
        def _do_without_validation(self, _payload: bytes):
            def work() -> None:
                updated_at.append(time.monotonic())
                updated.set()

            assert defer_card_update(work) is True
            return None

    class _Client:
        _event_handler = _Handler()

        def _fmt_log(self, fmt: str, *args: object) -> str:
            return fmt.format(*args)

        async def _write_message(self, data: bytes) -> None:
            written_at.append(time.monotonic())
            wrote.set()
            frame = Frame()
            frame.ParseFromString(data)
            body = json.loads(frame.payload.decode())
            assert body["code"] == 200

    ack.begin_card_http()
    started = time.monotonic()

    def run_frame() -> None:
        frame = Frame()
        for key, value in (
            ("message_id", "m5"),
            ("trace_id", "t5"),
            ("sum", "1"),
            ("seq", "0"),
            ("type", "card"),
        ):
            header = frame.headers.add()
            header.key = key
            header.value = value
        frame.payload = b"{}"
        frame.SeqID = 5
        frame.LogID = 5
        frame.service = 1
        frame.method = 1
        asyncio.run(ws_mod.Client._handle_data_frame(_Client(), frame))

    frame_thread = threading.Thread(target=run_frame)
    frame_thread.start()
    try:
        assert wrote.wait(1)
        assert written_at[0] - started < 0.4
        assert not updated.is_set()
        assert ack._on_wire > 0
        time.sleep(0.05)
        assert not updated.is_set()
        http_ended_at.append(time.monotonic())
        ack.end_card_http()
        assert updated.wait(1)
        assert updated_at[0] - http_ended_at[0] >= 0.12
    finally:
        if ack._on_wire:
            ack.end_card_http()
        frame_thread.join(1)
        ack._release.set()
        ack._overlap_hold = 0


def test_overlap_hold_blocks_the_four_second_auto_release(monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.05)
    monkeypatch.setattr(ack, "_ACK_WAIT_MARGIN_SEC", 0.05)
    released = threading.Event()

    def waiter() -> None:
        ack.wait_card_ack()
        released.set()

    ack.begin_card_http()
    gen = ack.begin_card_ack()
    thread = threading.Thread(target=waiter)
    thread.start()
    try:
        assert _wait(lambda: thread.is_alive())
        ack.finish_card_ack(gen, [], overlapped=True)
        time.sleep(0.3)
        assert not released.is_set()
        ack.end_card_http()
        assert released.wait(1)
    finally:
        if ack._on_wire:
            ack.end_card_http()
        ack._release.set()
        ack._overlap_hold = 0
        thread.join(1)


def test_old_click_stays_queued_when_release_is_set_early(monkeypatch):
    import bridge.feishu.ack_queue as ack

    monkeypatch.setattr(ack, "ACK_QUIET_SEC", 0.2)
    ran: list[str] = []
    first = ack.begin_card_ack()
    second = ack.begin_card_ack()
    ack.finish_card_ack(first, [lambda: ran.append("old")])
    ack._release.set()
    time.sleep(0.35)
    assert ran == []
    ack.finish_card_ack(second, [lambda: ran.append("new")])
    assert _wait(lambda: sorted(ran) == ["new", "old"])


def test_second_submit_log_does_not_overwrite_the_first(monkeypatch):
    import bridge.feishu.ack_queue as ack

    token = ack.mark_ack_thread()
    try:
        first = ack.begin_form_submit_log("om_ask", will_patch=True)
        assert ack.note_form_submit_ack(on_wire=True, overlapped=True) == ""
        second = ack.begin_form_submit_log("om_ask", will_patch=True)
        assert first != second
        assert ack.note_form_submit_ack(on_wire=False, overlapped=False) == ""
        first_line = ack.finish_form_submit_log(first, "sent")
        second_line = ack.finish_form_submit_log(second, "sent")
    finally:
        ack.unmark_ack_thread(token)
    assert "网上有更新=是" in first_line
    assert "overlapped=是" in first_line
    assert "回执耗时=" in first_line
    assert "patch code=0" in first_line
    assert "网上有更新=否" in second_line
    assert "overlapped=否" in second_line
    for line in (first_line, second_line):
        assert "token" not in line
        assert "111" not in line
        assert "q0" not in line


def test_reading_card_epoch_does_not_wait_for_feishu_http(tmp_path: Path):
    bot = _bot(tmp_path)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with bot._http_lock:
            held.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(1)
    began = time.monotonic()
    assert bot._card_progress_open("oc_1") == (0, True)
    elapsed = time.monotonic() - began
    release.set()
    thread.join(2)
    assert elapsed < 0.3


def test_progress_patch_leaves_the_state_lock_and_drops_a_stale_epoch(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._status_ids["oc_1"] = "om"
    seen: dict[str, bool] = {}
    sent: list[str] = []

    class _Resp:
        def success(self) -> bool:
            return True

    class _Message:
        def patch(self, _request: object) -> _Resp:
            seen["api"] = bot._api_lock.locked()
            seen["http"] = bot._http_lock.locked()
            sent.append("patch")
            return _Resp()

    bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=_Message())))
    bot._patch_post("om", "还在", chat_id="oc_1", running=True, epoch=0)
    assert seen == {"api": False, "http": True}
    assert sent == ["patch"]

    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with bot._http_lock:
            held.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(1)
    bot._seal_card_epoch("oc_1")
    release.set()
    bot._patch_post("om", "晚到", chat_id="oc_1", running=True, epoch=0)
    thread.join(2)
    assert sent == ["patch"]


def _plan_accept_click(bot, message_id: str = "om_plan"):

    gate = _sender_gate()
    gate._kind = "plan"
    gate._spec = {"name": "计划", "plan": "改一处"}
    gate.plan_message_id = message_id
    bot._gates["oc_1"] = gate
    click = SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(value={"t": gate.token, "k": "plan", "o": "accept"}, form_value=None),
            operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id=message_id, open_chat_id="oc_1"),
        )
    )
    return gate, click


def test_card_click_before_save_asks_to_retry(tmp_path: Path):
    bot = _bot(tmp_path)
    gate, click = _plan_accept_click(bot)

    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    bot._gate_for_token = boom
    response = bot._on_card(click)
    assert response.toast.content == "没记下，请再点一次"
    assert gate.pending()


def test_card_click_after_save_keeps_received(tmp_path: Path):
    bot = _bot(tmp_path)
    gate, click = _plan_accept_click(bot)

    def boom(_work):
        raise RuntimeError("boom")

    bot._defer_card = boom
    response = bot._on_card(click)
    assert response.toast.content == "已收到"
    assert gate.public_result()["outcome"] == "accepted"


def test_late_progress_does_not_cover_the_final_card(tmp_path: Path):
    bot = _bot(tmp_path)
    patched: list[str] = []
    bot._patch_post = lambda *_args, **_kwargs: patched.append(_args[1])
    bot._status_ids["oc_1"] = "om"
    bot._progress_views["oc_1"] = {"summary": "跑着", "started": time.monotonic()}
    bot._progress_hold["oc_1"] = {"stopped": False}
    bot._mark_status("oc_1", "已收到提交，正在继续。", running=True, epoch=0)
    assert patched[0].startswith("已收到提交，正在继续。")
    bot._seal_card_epoch("oc_1")
    bot._mark_status("oc_1", "先不配，等你下次 @。", running=True, epoch=0)
    assert len(patched) == 1
    assert bot._progress_views["oc_1"]["summary"] == "已收到提交，正在继续。"
    bot._mark_status("oc_1", "这一轮已停止，对话还在。", running=False)
    assert patched[-1] == "这一轮已停止，对话还在。"


def test_continue_text_waits_while_stopping_text_still_shows(tmp_path: Path):
    bot = _bot(tmp_path)
    patched: list[str] = []
    bot._patch_post = lambda *_args, **_kwargs: patched.append(_args[1])
    bot._status_ids["oc_1"] = "om"
    bot._progress_hold["oc_1"] = {"stopped": True}
    bot._card_epoch["oc_1"] = 3
    bot._mark_status("oc_1", "已收到提交，正在继续。", running=True, epoch=3)
    bot._mark_status("oc_1", "正在停止中", running=False, epoch=3)
    assert patched == ["正在停止中"]


def test_later_click_keeps_the_choice_and_drops_a_late_progress_update(tmp_path: Path):

    bot = _bot(tmp_path)
    gate = _sender_gate()
    gate._kind = "ask"
    gate._spec = {}
    bot._gates["oc_1"] = gate
    bot._status_ids["oc_1"] = "om_status"
    patched: list[str] = []
    bot._patch_card = lambda *_args, **_kwargs: None
    bot._patch_post = lambda *_args, **_kwargs: patched.append(_args[1])
    works: list = []
    bot._defer_card = lambda work: works.append(work)
    data = SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(value={"t": gate.token, "k": "ask", "o": "later"}, form_value=None),
            operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id="om_ask", open_chat_id="oc_1"),
        )
    )
    response = bot._on_card(data)
    assert response.toast.content == "已暂缓"
    assert gate.public_result()["outcome"] == "later"
    bot._seal_card_epoch("oc_1")
    works[0]()
    assert patched == []
    again = bot._on_card(data)
    assert again.toast.content == "已暂缓"
    assert gate.public_result()["outcome"] == "later"


def _ask_spec() -> dict:
    return {
        "title": "卡片测试",
        "intro": "看一下",
        "questions": [
            {"id": "show", "prompt": "显示是否正常\n选一个就行", "kind": "text"},
        ],
    }


def _form_click(gate, form_value: dict):
    return SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(value={"t": gate.token, "k": "ask"}, form_value=form_value),
            operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id="om_ask", open_chat_id="oc_1"),
        )
    )


def _open_ask(bot, *, card: bool = True, message_id: str = "om_ask"):

    gate = _sender_gate()
    gate._kind = "ask"
    gate._spec = _ask_spec()
    gate.ask_is_card = card
    gate.ask_message_id = message_id
    bot._gates["oc_1"] = gate
    return gate


def test_progress_stays_quiet_while_a_form_is_open():
    from bridge.feishu.turn import progress_should_wait

    assert progress_should_wait("等待你选择", False)
    assert progress_should_wait("等待你确认计划", False)
    assert progress_should_wait("正在查看代码", True)
    assert not progress_should_wait("正在查看代码", False)


def test_form_submit_shows_answers_while_waiting_then_the_final_card(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot)
    cards: list[tuple[str, dict]] = []
    statuses: list = []
    bot._patch_card = lambda message_id, card: cards.append((message_id, card))
    bot._mark_status = lambda *args, **kwargs: statuses.append(args)
    bot._defer_card = lambda work: work()
    response = bot._on_card(_form_click(gate, {"q0": "111"}))
    assert response.toast.content == "已提交"
    assert statuses == []
    assert cards == []
    waiting = response.card.data
    assert waiting["header"]["template"] == "orange"
    assert waiting["header"]["subtitle"]["content"] == "已提交，等待执行"
    waiting_blob = json.dumps(waiting, ensure_ascii=False)
    assert "111" in waiting_blob
    assert "等待操作执行" in waiting_blob
    assert '"tag": "button"' not in waiting_blob
    assert '"tag": "input"' not in waiting_blob
    again = bot._on_card(_form_click(gate, {"q0": "222"}))
    assert again.toast.content == "已提交"
    assert again.card is None
    assert len(gate.submitted_forms) == 1
    assert cards == []
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "done")
    done = cards[-1][1]
    assert done["header"]["template"] == "green"
    done_blob = json.dumps(done, ensure_ascii=False)
    assert "111" in done_blob
    assert "等待操作执行" not in done_blob
    assert len(cards) == 1
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "stopped")
    stopped = cards[-1][1]
    assert stopped["header"]["template"] == "grey"
    assert stopped["body"]["elements"][0]["content"] == "这一轮已停止。"
    assert "111" in json.dumps(stopped, ensure_ascii=False)
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "failed")
    failed = cards[-1][1]
    assert failed["header"]["template"] == "red"
    assert failed["body"]["elements"][0]["content"] == "处理失败。"


def test_old_form_cannot_answer_the_new_question(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot, message_id="om_new")
    cards: list = []
    bot._patch_card = lambda *_args, **_kwargs: cards.append(_args)
    bot._defer_card = lambda work: work()
    stale = _form_click(gate, {"q0": "111"})
    stale.event.context.open_message_id = "om_old"
    response = bot._on_card(stale)
    assert response.toast.content == "这张卡片上的一轮已经结束"
    assert gate.pending()
    assert gate.submitted_forms == []
    assert cards == []


def test_unsubmitted_form_closes_when_the_turn_stops(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot)
    cards: list[dict] = []
    bot._patch_card = lambda _message_id, card: cards.append(card)
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "stopped")
    assert cards[0]["header"]["template"] == "grey"
    blob = json.dumps(cards[0], ensure_ascii=False)
    assert "这一轮已停止。" in blob
    assert '"tag": "button"' not in blob
    assert "（空）" not in blob
    cards.clear()
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "done")
    assert "这轮问题已经结束。" in json.dumps(cards[0], ensure_ascii=False)
    assert '"tag": "button"' not in json.dumps(cards[0], ensure_ascii=False)


def test_earlier_open_card_closes_without_covering_the_submitted_one(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot, message_id="om_new")
    gate.note_ask_card("om_old", {"title": "旧题", "intro": "旧说明", "questions": []})
    gate.note_ask_card("om_new", _ask_spec())
    assert gate.submit_form({"q0": "111"})
    cards: list[tuple[str, dict]] = []
    bot._patch_card = lambda message_id, card: cards.append((message_id, card))
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "done")
    by_id = {message_id: card for message_id, card in cards}
    new_blob = json.dumps(by_id["om_new"], ensure_ascii=False)
    old_blob = json.dumps(by_id["om_old"], ensure_ascii=False)
    assert by_id["om_new"]["header"]["template"] == "green"
    assert "111" in new_blob
    assert "这轮问题已经结束。" not in new_blob
    assert "这轮问题已经结束。" in old_blob
    assert "旧说明" in old_blob
    assert '"tag": "button"' not in old_blob


def test_ask_timeout_becomes_a_summary_and_stays_that_way(tmp_path: Path):

    bot = _bot(tmp_path)
    gate = _sender_gate()
    spec = _ask_spec()
    seen: list[str] = []

    def on_ask(current: dict) -> None:
        gate.ask_is_card = True
        gate.ask_message_id = "om_ask"
        gate.note_ask_card("om_ask", current)

    gate.on_ask = on_ask
    gate.on_expired = lambda kind, result: seen.append(kind) or bot._show_expired(gate, kind, result)
    gate._event.wait = lambda timeout=None: False
    cards: list[tuple[str, dict]] = []
    bot._patch_card = lambda message_id, card: cards.append((message_id, card))
    result = gate.ask(spec)
    assert result["outcome"] == "skipped"
    assert seen == ["ask"]
    blob = json.dumps(cards[0][1], ensure_ascii=False)
    assert cards[0][0] == "om_ask"
    assert cards[0][1]["header"]["template"] == "grey"
    assert "超时未填写。" in blob
    assert "未填写" in blob
    assert "显示是否正常" in blob
    assert '"tag": "button"' not in blob
    assert '"tag": "input"' not in blob
    before = len(cards)
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "done")
    assert len(cards) == before + 1
    again = json.dumps(cards[-1], ensure_ascii=False)
    assert "超时未填写。" in again
    assert "这轮问题已经结束。" not in again


def test_cancel_does_not_mark_the_form_as_timed_out():

    gate = _sender_gate()
    gate._begin("ask", _ask_spec())
    gate.ask_is_card = True
    gate.ask_message_id = "om_ask"
    called: list[str] = []
    gate.on_expired = lambda kind, _result: called.append(kind)
    box: dict[str, dict] = {}

    def wait() -> None:
        box["result"] = gate._wait("等待选择超时，请在飞书里直接说明你的选择。")

    thread = threading.Thread(target=wait)
    thread.start()
    assert _wait(lambda: thread.is_alive())
    gate.cancel()
    thread.join(2)
    assert not thread.is_alive()
    assert box["result"]["outcome"] == "cancelled"
    assert called == []
    assert gate.timeout_cards() == []


def test_finished_card_is_not_covered_by_a_late_waiting_patch(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot)
    cards: list[dict] = []
    bot._patch_card = lambda _message_id, card: cards.append(card)
    works: list = []
    bot._defer_card = lambda work: works.append(work)
    response = bot._on_card(_form_click(gate, {"q0": "111"}))
    assert response.toast.content == "已提交"
    assert response.card.data["header"]["template"] == "orange"
    assert works == []
    assert cards == []
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "done")
    assert len(cards) == 1
    assert cards[0]["header"]["template"] == "green"


def test_waiting_patch_blocks_until_it_finishes_then_the_result_wins(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot)
    cards: list[dict] = []
    release = threading.Event()
    inside = threading.Event()

    def patch(_message_id, card):
        if card["header"]["template"] == "orange":
            inside.set()
            assert release.wait(2)
        cards.append(card)

    bot._patch_card = patch
    works: list = []
    bot._defer_card = lambda work: works.append(work)
    assert bot._on_card(_form_click(gate, {"q0": "111"})).toast.content == "已提交"
    assert cards == []
    assert works == []
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "done")
    assert [card["header"]["template"] for card in cards] == ["green"]


def test_blank_form_stays_open_and_text_fallback_is_not_patched(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot, card=False, message_id="om_ask")
    cards: list = []
    bot._patch_card = lambda *_args, **_kwargs: cards.append(_args)
    bot._defer_card = lambda work: work()
    blank = bot._on_card(_form_click(gate, {"other": "x"}))
    assert blank.toast.content == "请先填写，再点提交"
    assert gate.pending()
    filled = bot._on_card(_form_click(gate, {"q0": "111"}))
    assert filled.toast.content == "已提交"
    assert cards == []
    assert gate.submitted_forms == []


def test_submit_is_recorded_before_the_model_resumes(tmp_path: Path):
    gate = _open_ask(_bot(tmp_path))
    seen: list[int] = []
    ready = threading.Event()

    def watcher():
        ready.set()
        assert gate._event.wait(2)
        seen.append(len(gate.submitted_forms))

    thread = threading.Thread(target=watcher)
    thread.start()
    assert ready.wait(1)
    assert gate.submit_text("111") == "done"
    thread.join(2)
    assert seen == [1]
    assert gate.submit_text("222") == "miss"
    assert len(gate.submitted_forms) == 1


def test_same_ask_call_does_not_send_a_second_card():

    gate = _sender_gate()
    sent: list[str] = []

    def on_ask(spec: dict) -> None:
        gate.ask_is_card = True
        gate.ask_message_id = f"om_{len(sent) + 1}"
        gate.note_ask_card(gate.ask_message_id, spec)
        sent.append(gate.ask_message_id)

    gate.on_ask = on_ask
    spec = _ask_spec()

    def submit_when_open() -> None:
        assert _wait(lambda: gate.pending())
        assert gate.submit_form({"q0": "111"})

    thread = threading.Thread(target=submit_when_open)
    thread.start()
    first = gate.ask(spec, call_id="call-1")
    thread.join(2)
    assert first["outcome"] == "answered"
    assert first["answers"][0]["text"] == "111"

    replay = gate.ask(spec, call_id="call-1")
    assert replay["answers"][0]["text"] == "111"
    assert len(sent) == 1
    assert len(gate.submitted_forms) == 1

    def submit_second() -> None:
        assert _wait(lambda: gate.pending() and gate.ask_message_id == "om_2")
        assert gate.submit_form({"q0": "222"})

    again = threading.Thread(target=submit_second)
    again.start()
    second = gate.ask(spec, call_id="call-2")
    again.join(2)
    assert second["answers"][0]["text"] == "222"
    assert sent == ["om_1", "om_2"]
    assert [form.message_id for form in gate.submitted_forms] == ["om_1", "om_2"]


def test_overlapping_ask_retry_waits_for_the_first_card():

    gate = _sender_gate()
    sent: list[int] = []
    started = threading.Event()

    def on_ask(_spec: dict) -> None:
        gate.ask_is_card = True
        gate.ask_message_id = "om_ask"
        sent.append(1)
        started.set()

    gate.on_ask = on_ask
    results: list[dict] = []

    def run() -> None:
        results.append(gate.ask(_ask_spec(), call_id="call-1"))

    first = threading.Thread(target=run)
    second = threading.Thread(target=run)
    first.start()
    assert started.wait(2)
    second.start()
    assert _wait(lambda: second.is_alive() and len(sent) == 1)
    assert gate.submit_form({"q0": "111"})
    first.join(2)
    second.join(2)
    assert sent == [1]
    assert len(results) == 2
    assert results[0]["answers"][0]["text"] == "111"
    assert results[1]["answers"][0]["text"] == "111"
    assert len(gate.submitted_forms) == 1


def test_second_ask_keeps_the_first_card_snapshot():

    gate = _sender_gate()
    spec = _ask_spec()
    gate._begin("ask", spec)
    gate.ask_is_card = True
    gate.ask_message_id = "om1"
    assert gate.submit_form({"q0": "111"})
    gate._begin("ask", {"title": "第二题", "questions": [{"id": "b", "prompt": "乙", "kind": "text"}]})
    gate.ask_is_card = True
    gate.ask_message_id = "om2"
    assert len(gate.submitted_forms) == 1
    assert gate.submitted_forms[0].message_id == "om1"
    assert gate.submitted_forms[0].spec["title"] == "卡片测试"
    assert gate.submitted_forms[0].result["answers"][0]["text"] == "111"
    spec["title"] = "改了"
    assert gate.submitted_forms[0].spec["title"] == "卡片测试"


def test_later_card_is_left_alone_when_the_turn_ends(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot)
    gate.note_ask_card("om_ask", _ask_spec())
    cards: list[dict] = []
    bot._patch_card = lambda _message_id, card: cards.append(card)
    bot._defer_card = lambda work: work()
    later = bot._on_card(
        SimpleNamespace(
            event=SimpleNamespace(
                action=SimpleNamespace(
                    value={"t": gate.token, "k": "ask", "o": "later"},
                    form_value=None,
                ),
                operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id="om_ask", open_chat_id="oc_1"),
            )
        )
    )
    assert later.toast.content == "已暂缓"
    assert cards[-1]["body"]["elements"][-1]["content"] == "已暂缓。准备好后直接留言。"
    assert gate.form_answered_at is not None
    before = len(cards)
    bot._settle_submitted_forms(SimpleNamespace(gate=gate), "done")
    assert len(cards) == before


def test_stale_later_click_does_not_close_the_current_question(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot, message_id="om_new")
    cards: list = []
    bot._patch_card = lambda *_args, **_kwargs: cards.append(_args)
    bot._defer_card = lambda work: work()
    stale = bot._on_card(
        SimpleNamespace(
            event=SimpleNamespace(
                action=SimpleNamespace(
                    value={"t": gate.token, "k": "ask", "o": "later"},
                    form_value=None,
                ),
                operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id="om_old", open_chat_id="oc_1"),
            )
        )
    )
    assert stale.toast.content == "这张卡片上的一轮已经结束"
    assert gate.pending()
    assert gate.public_result() == {}
    assert cards == []


def test_stale_plan_click_does_not_rewrite_the_plan(tmp_path: Path):

    bot = _bot(tmp_path)
    gate = _sender_gate()
    gate._kind = "plan"
    gate._spec = {"title": "计划", "summary": "先改文档"}
    gate.plan_message_id = "om_plan"
    bot._gates["oc_1"] = gate
    cards: list = []
    bot._patch_card = lambda *_args, **_kwargs: cards.append(_args)
    bot._defer_card = lambda work: work()
    stale = bot._on_card(
        SimpleNamespace(
            event=SimpleNamespace(
                action=SimpleNamespace(
                    value={"t": gate.token, "k": "plan", "o": "accept"},
                    form_value=None,
                ),
                operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id="om_old", open_chat_id="oc_1"),
            )
        )
    )
    assert stale.toast.content == "这张卡片上的一轮已经结束"
    assert gate.pending()
    assert cards == []


def test_later_click_does_not_cover_a_submitted_form(tmp_path: Path):
    bot = _bot(tmp_path)
    gate = _open_ask(bot)
    cards: list[dict] = []
    bot._patch_card = lambda _message_id, card: cards.append(card)
    bot._defer_card = lambda work: work()
    submitted = bot._on_card(_form_click(gate, {"q0": "111"}))
    assert submitted.toast.content == "已提交"
    later = bot._on_card(
        SimpleNamespace(
            event=SimpleNamespace(
                action=SimpleNamespace(
                    value={"t": gate.token, "k": "ask", "o": "later"},
                    form_value=None,
                ),
                operator=SimpleNamespace(open_id="ou_owner"), context=SimpleNamespace(open_message_id="om_ask", open_chat_id="oc_1"),
            )
        )
    )
    assert later.toast.content == "这轮选择已经结束"
    assert gate.public_result()["outcome"] == "answered"
    assert cards == []


def _text_event(text: str, *, chat_type: str = "p2p", mentions: list | None = None) -> SimpleNamespace:
    message = SimpleNamespace(
        message_id="om_user",
        chat_id="oc_1",
        chat_type=chat_type,
        message_type="text",
        content=json.dumps({"text": text}, ensure_ascii=False),
        mentions=mentions or [],
        root_id="",
        parent_id="",
        thread_id="",
        create_time=str(int(time.time() * 1000)),
    )
    return SimpleNamespace(
        _conv_id="oc_1",
        event=SimpleNamespace(message=message, sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"))),
    )


def test_text_reply_does_not_submit_or_patch_an_open_ask_card(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    gate = _open_ask(bot)
    cards: list[tuple[str, dict]] = []
    queued: list[str] = []
    bot._patch_card = lambda message_id, card: cards.append((message_id, card))
    bot._mark_status = lambda *args, **kwargs: None
    bot._reply = lambda *args, **kwargs: "om_reply"
    bot._enqueue = lambda chat_id, data, prompt_override=None, **kwargs: queued.append(chat_id)
    bot._ingest(_text_event("111"))
    assert cards == []
    assert queued == ["oc_1"]
    assert gate.pending()
    assert gate.public_result() == {}


def test_mention_and_new_chat_do_not_close_an_open_ask_card(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    bot.config.new_chat_command = "/newchat"
    gate = _open_ask(bot)
    cards: list = []
    queued: list[str] = []
    bot._patch_card = lambda *args, **kwargs: cards.append(args)
    bot._enqueue = lambda chat_id, data, prompt_override=None, **kwargs: queued.append(
        json.loads(data.event.message.content)["text"]
    )
    bot._begin_new_chat = lambda data: (_ for _ in ()).throw(AssertionError("new chat"))
    bot._stop_current = lambda data, chat_id: (_ for _ in ()).throw(AssertionError("stop"))
    mention = SimpleNamespace(key="@_user_1", name="机器人", id=SimpleNamespace(open_id="ou_bot"))
    bot._ingest(_text_event("@_user_1 改一下备注", mentions=[mention]))
    bot._ingest(_text_event("/newchat"))
    assert cards == []
    assert gate.pending()
    assert queued == ["@_user_1 改一下备注", "/newchat"]


def test_stop_command_stops_the_turn_while_an_ask_card_is_open(tmp_path: Path):
    """卡片上没有停止按钮，填写表开着时 /stop 是唯一能停的办法。"""
    bot = _bot(tmp_path)
    bot._want_running = True
    gate = _open_ask(bot)
    stopped: list[str] = []
    queued: list[str] = []
    bot._enqueue = lambda chat_id, data, prompt_override=None, **kwargs: queued.append(chat_id)
    bot._stop_current = lambda data, chat_id: stopped.append(chat_id)
    bot._ingest(_text_event("/stop"))
    assert stopped == [gate.chat_id]
    assert queued == []


def test_stopall_is_not_queued_while_an_ask_card_is_open(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    gate = _open_ask(bot)
    stopped: list[str] = []
    queued: list[str] = []
    bot._enqueue = lambda chat_id, data, prompt_override=None, **kwargs: queued.append(chat_id)
    bot._stop_all = lambda data, chat_id: stopped.append(chat_id)
    bot._ingest(_text_event("/stopall 别跑了"))
    assert stopped == [gate.chat_id]
    assert queued == []
    assert gate.pending()  # 还没进停止函数；填写表不会把这条指令当成答案


def test_plan_text_still_submits_while_a_plan_card_is_open(tmp_path: Path):

    bot = _bot(tmp_path)
    bot._want_running = True
    gate = _sender_gate()
    gate._kind = "plan"
    gate._spec = {"name": "计划", "overview": "", "plan": "改一下", "todos": []}
    gate.plan_message_id = "om_plan"
    bot._gates["oc_1"] = gate
    cards: list[str] = []
    bot._patch_card = lambda message_id, card: cards.append(message_id)
    bot._mark_status = lambda *args, **kwargs: None
    bot._reply = lambda *args, **kwargs: "om_reply"
    bot._enqueue = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("queued"))
    bot._ingest(_text_event("接受"))
    assert cards == ["om_plan"]
    assert gate.public_result()["outcome"] == "accepted"
    assert not gate.pending()


def test_new_chat_arriving_while_ask_is_open_stays_queued_after_submit(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    bot.config.new_chat_command = "/newchat"
    gate = _open_ask(bot)
    data = _text_event("/newchat")
    setattr(data, "_ask_open_at_arrival", bot._ask_form_open("oc_1", data))
    assert gate.submit_form({"q0": "111"})
    called: list[str] = []
    bot._begin_new_chat = lambda _data: called.append("new")
    bot._stop_current = lambda _data, _chat_id: called.append("stop")
    bot._enqueue = lambda chat_id, _data, prompt_override=None, **kwargs: called.append(chat_id)
    bot._ingest(data)
    assert called == ["oc_1"]
    assert gate.public_result()["outcome"] == "answered"


def test_text_fallback_still_accepts_a_typed_answer(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    gate = _open_ask(bot, card=False, message_id="om_text")
    bot._patch_card = lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("patch"))
    bot._mark_status = lambda *_args, **_kwargs: None
    bot._reply = lambda *_args, **_kwargs: "om_reply"
    bot._enqueue = lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("queue"))
    bot._ingest(_text_event("就这个"))
    assert not gate.pending()
    assert gate.public_result()["outcome"] == "answered"


def test_answer_arriving_during_card_claim_submits_after_text_fallback(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    gate = _open_ask(bot, card=False, message_id="om_text")
    data = _text_event("提交")
    setattr(data, "_ask_open_at_arrival", True)
    bot._mark_status = lambda *_args, **_kwargs: None
    bot._reply = lambda *_args, **_kwargs: "om_reply"
    bot._enqueue = lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("queue"))
    bot._ingest(data)
    assert gate.public_result()["outcome"] == "answered"
    assert gate.public_result()["text"] == "提交"


def test_bare_submit_word_is_held_only_while_the_ask_is_a_card():

    gate = _sender_gate()
    gate._begin("ask", _ask_spec())
    assert gate.ask_is_card
    assert gate.submit_text("提交") == "hold"
    assert gate.pending()
    gate.ask_is_card = False
    assert gate.submit_text("提交") == "done"
    assert gate.public_result()["text"] == "提交"


def test_new_chat_cutoff_is_removed_when_a_form_opens_before_it_runs(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    bot.config.new_chat_command = "/newchat"
    data = _text_event("/newchat")
    data.event.message.create_time = "1700000005000"
    bot._arm_new_chat_cutoff(data)
    assert bot._chat_accept_after["oc_1"] == 1700000005000
    _open_ask(bot)
    queued: list[str] = []
    bot._begin_new_chat = lambda _data: (_ for _ in ()).throw(AssertionError("new"))
    bot._enqueue = lambda chat_id, _data, prompt_override=None, **kwargs: queued.append(chat_id)
    bot._ingest(data)
    assert queued == ["oc_1"]
    assert bot._chat_accept_after.get("oc_1", 0) == 0


def test_two_unrun_new_chats_clear_the_cutoff(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    bot.config.new_chat_command = "/newchat"
    first = _text_event("/newchat")
    first.event.message.message_id = "om_a"
    first.event.message.create_time = "1700000001000"
    second = _text_event("/newchat")
    second.event.message.message_id = "om_b"
    second.event.message.create_time = "1700000002000"
    bot._arm_new_chat_cutoff(first)
    bot._arm_new_chat_cutoff(second)
    assert bot._chat_accept_after["oc_1"] == 1700000002000
    _open_ask(bot)
    bot._begin_new_chat = lambda _data: (_ for _ in ()).throw(AssertionError("new"))
    bot._enqueue = lambda *_args, **_kwargs: None
    bot._ingest(first)
    bot._ingest(second)
    assert bot._chat_accept_after.get("oc_1", 0) == 0

    bot = _bot(tmp_path)
    bot._want_running = True
    bot.config.new_chat_command = "/newchat"
    first = _text_event("/newchat")
    first.event.message.message_id = "om_a"
    first.event.message.create_time = "1700000001000"
    second = _text_event("/newchat")
    second.event.message.message_id = "om_b"
    second.event.message.create_time = "1700000002000"
    bot._arm_new_chat_cutoff(first)
    bot._arm_new_chat_cutoff(second)
    _open_ask(bot)
    bot._begin_new_chat = lambda _data: (_ for _ in ()).throw(AssertionError("new"))
    bot._enqueue = lambda *_args, **_kwargs: None
    bot._ingest(second)
    bot._ingest(first)
    assert bot._chat_accept_after.get("oc_1", 0) == 0


def test_executed_new_chat_keeps_its_cutoff(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = True
    bot.config.new_chat_command = "/newchat"
    data = _text_event("/newchat")
    data.event.message.create_time = "1700000005000"
    bot._arm_new_chat_cutoff(data)
    called: list[str] = []
    bot._begin_new_chat = lambda _data: called.append("new")
    bot._ingest(data)
    assert called == ["new"]
    assert bot._chat_accept_after["oc_1"] == 1700000005000


def test_new_chat_cutoff_uses_the_raw_event_time(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.config.new_chat_command = "/newchat"
    data = _text_event("/newchat")
    data.event.message.create_time = ""
    setattr(data, "_raw_event", {"event": {"message": {"create_time": "1700000001000"}}})
    bot._arm_new_chat_cutoff(data)
    assert bot._chat_accept_after["oc_1"] == 1700000001000
    assert bot._historical_reason(data) is None


def test_new_chat_cutoff_is_not_armed_while_ask_form_is_open(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.config.new_chat_command = "/newchat"
    _open_ask(bot)
    data = _text_event("/newchat")
    if not bot._ask_form_open("oc_1", data):
        bot._arm_new_chat_cutoff(data)
    assert bot._chat_accept_after.get("oc_1", 0) == 0
    bot._gates.clear()
    bot._arm_new_chat_cutoff(data)
    assert bot._chat_accept_after.get("oc_1", 0) > 0


def test_ask_text_fallback_is_not_treated_as_a_card(tmp_path: Path):
    bot = _bot(tmp_path)

    def fail(*_args, **_kwargs):
        raise RuntimeError("no card")

    bot._send_open_api = fail
    bot._reply = lambda *_args, **_kwargs: "om_text"
    message_id, is_card = bot._send_ask_card(SimpleNamespace(), {"schema": "2.0"}, "请打字")
    assert message_id == "om_text"
    assert is_card is False
    bot._send_open_api = lambda *_args, **_kwargs: "om_card"
    message_id, is_card = bot._send_ask_card(SimpleNamespace(), {"schema": "2.0"}, "请打字")
    assert message_id == "om_card"
    assert is_card is True

    def empty_card(_data, msg_type, _content, quote_user=False):
        if msg_type == "interactive":
            return ""
        return "om_text"

    bot._send_open_api = empty_card
    message_id, is_card = bot._send_ask_card(SimpleNamespace(), {"schema": "2.0"}, "请打字")
    assert message_id == "om_text"
    assert is_card is False

    replies: list[str] = []

    def send(_data, msg_type, _content, quote_user=False):
        if msg_type == "interactive":
            raise RuntimeError("no card")
        return "om_text"

    bot._send_open_api = send
    bot._reply = lambda *_args, **_kwargs: replies.append("reply") or "om_reply"
    message_id, is_card = bot._send_ask_card(SimpleNamespace(), {"schema": "2.0"}, "请打字", mention_open_ids=["ou_a"])
    assert message_id == "om_text"
    assert is_card is False
    assert replies == []


def test_submitted_form_mode_uses_stop_before_failure(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._reject_historical = lambda _data: False
    turn = SimpleNamespace(job_gen=None, chat_id="oc_1", data=None)
    assert bot._submitted_form_mode(turn, {"ok": True, "status": "finished"}) == "done"
    assert bot._submitted_form_mode(turn, {"ok": False, "status": "error"}) == "failed"
    assert bot._submitted_form_mode(turn, {"ok": True, "status": "cancelled"}) == "stopped"
    assert bot._submitted_form_mode(turn, None, failed=True) == "failed"
    turn.job_gen = 1
    bot._gen["oc_1"] = 2
    assert bot._submitted_form_mode(turn, {"ok": True}, failed=True) == "stopped"


def test_message_is_kept_while_connection_is_reconnecting(tmp_path: Path):
    bot = _bot(tmp_path)
    seen: list[str] = []

    class _Executor:
        def submit(self, fn, data):
            fn(data)

    bot._ingest = lambda data: seen.append(data.event.message.message_id)
    bot._want_running = True
    bot._running = False
    bot._executor = _Executor()
    bot.config.owner_open_ids = {"ou_owner"}
    message = SimpleNamespace(
        message_id="om_keep",
        chat_id="oc_p2p",
        chat_type="p2p",
        message_type="text",
        content=json.dumps({"text": "还在吗"}),
        mentions=[],
        root_id="",
        parent_id="",
        thread_id="",
        create_time=str(int(time.time() * 1000)),
    )
    sender = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"))
    bot._on_message(SimpleNamespace(event=SimpleNamespace(message=message, sender=sender)))
    assert seen == ["om_keep"]


def test_reconnecting_ingest_still_enqueues(tmp_path: Path):
    bot = _bot(tmp_path)
    queued: list[str] = []
    bot._enqueue = lambda chat_id, data, prompt_override=None, **kwargs: queued.append(chat_id)
    bot._want_running = True
    bot._running = False
    message = SimpleNamespace(
        message_id="om_gap",
        chat_id="oc_p2p",
        chat_type="p2p",
        message_type="text",
        content=json.dumps({"text": "维护几点"}),
        mentions=[],
        root_id="",
        parent_id="",
        thread_id="",
        create_time=str(int(time.time() * 1000)),
    )
    sender = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"))
    bot._ingest(SimpleNamespace(event=SimpleNamespace(message=message, sender=sender)))
    assert queued == ["oc_p2p"]


def test_stopped_ingest_forgets_the_message(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._want_running = False
    bot._running = False
    with bot._cache_lock:
        bot._processed_messages["oc_p2p"]["om_gap"] = time.time()
    message = SimpleNamespace(message_id="om_gap", chat_id="oc_p2p")
    bot._ingest(SimpleNamespace(event=SimpleNamespace(message=message, sender=None)))
    with bot._cache_lock:
        assert "om_gap" not in bot._processed_messages["oc_p2p"]


def test_group_poll_loop_does_not_pull_p2p(tmp_path: Path):
    bot = _bot(tmp_path)
    calls: list[str] = []
    bot._poll_threads_once = lambda: calls.append("topic")
    bot._poll_group_once = lambda: calls.append("group")
    bot._poll_p2p_once = lambda: calls.append("p2p")
    bot._poll_one_p2p = lambda: calls.append("one")
    bot._want_running = True
    bot._interruptible_sleep = lambda _sec: False
    bot._poll_loop(bot._ws_generation)
    assert calls == ["topic", "group"]


def test_p2p_lane_does_not_take_the_group_lock(tmp_path: Path):
    from lark_oapi.core.http.transport import Transport
    from lark_oapi.core.model import RequestOption

    from bridge.feishu.api_call import call_feishu
    from bridge.feishu.http_pool import (
        bind_p2p_transport,
        install_lark_http_session,
        p2p_session,
        shared_session,
        unbind_p2p_transport,
    )

    bot = _bot(tmp_path)
    seen: dict[str, bool] = {}

    def _call() -> None:
        seen["p2p"] = bot._p2p_http_lock.locked()
        seen["group"] = bot._http_lock.locked()

    bind_p2p_transport()
    try:
        call_feishu(bot, _call)
    finally:
        unbind_p2p_transport()
    assert seen == {"p2p": True, "group": False}

    install_lark_http_session()
    session = p2p_session()
    main_calls: list[str] = []
    p2p_calls: list[str] = []
    main_request = shared_session().request
    p2p_request = session.request

    def fake_main(method, url, **kwargs):
        main_calls.append(url)
        return SimpleNamespace(status_code=200, headers={}, content=b"{}")

    def fake_p2p(method, url, **kwargs):
        p2p_calls.append(url)
        return SimpleNamespace(status_code=200, headers={}, content=b"{}")

    shared_session().request = fake_main
    session.request = fake_p2p
    conf = SimpleNamespace(domain="https://example.test", timeout=5, source=None, extra_ua_tags=None)
    req = SimpleNamespace(
        http_method=SimpleNamespace(name="GET"),
        uri="/open-apis/im/v1/messages",
        paths=None,
        body=None,
        headers={},
        queries={},
        token_types=[],
    )
    try:
        bind_p2p_transport()
        Transport.execute(conf, req, RequestOption())
    finally:
        unbind_p2p_transport()
        shared_session().request = main_request
        session.request = p2p_request
    assert p2p_calls == ["https://example.test/open-apis/im/v1/messages"]
    assert main_calls == []


def _group_item(message_id, created, text, *, mention=False, thread_id="", root_id=""):
    mentions = []
    if mention:
        mentions = [SimpleNamespace(key="@_user_1", name="bot", id="ou_bot")]
    return SimpleNamespace(
        message_id=message_id,
        chat_id="oc_group",
        create_time=str(created),
        deleted=False,
        sender=SimpleNamespace(sender_type="user", id="ou_owner"),
        msg_type="text",
        body=SimpleNamespace(content=json.dumps({"text": text})),
        mentions=mentions,
        root_id=root_id,
        parent_id="",
        thread_id=thread_id,
        update_time=None,
    )


def test_bot_added_is_polled_before_chat_list_returns(tmp_path: Path):
    bot = _bot(tmp_path)
    added = SimpleNamespace(event=SimpleNamespace(chat_id="oc_new"))
    bot._on_bot_added(added)
    assert bot._known_group_chat_ids() == ["oc_new"]
    bot._on_bot_added(SimpleNamespace(event=SimpleNamespace(chat_id="not-a-chat")))
    bot._on_bot_deleted(added)
    assert bot._known_group_chat_ids() == []


def test_joined_group_stays_when_chat_list_fails(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._on_bot_added(SimpleNamespace(event=SimpleNamespace(chat_id="oc_new")))
    bot._running = True
    bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace()))
    bot._refresh_joined_groups(bot._lark_client)
    assert bot._known_group_chat_ids() == ["oc_new"]
    assert bot.current_groups() is None


def _chat_list(items):
    return SimpleNamespace(
        data=SimpleNamespace(items=items, has_more=False, page_token=""),
        code=0,
        msg="",
        success=lambda: True,
    )


def _group(chat_id, name, *, mode="group", status="normal", target=""):
    return SimpleNamespace(
        chat_id=chat_id,
        name=name,
        chat_mode=mode,
        chat_status=status,
        p2p_target_id=target,
    )


def test_current_groups_keep_names_and_skip_direct_chats(tmp_path: Path):
    bot = _bot(tmp_path)
    chats = [
        _group("oc_b", "演示开发组"),
        _group("oc_a", "测试组"),
        _group("oc_direct", "私聊", mode="p2p", target="ou_user"),
        _group("oc_gone", "已解散", status="dissolved"),
    ]
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(chat=SimpleNamespace(list=lambda _request: _chat_list(chats))))
    )
    assert bot.refresh_current_groups() is True
    assert bot.current_groups() == [("oc_b", "演示开发组"), ("oc_a", "测试组")]


def test_leave_groups_removes_only_this_bot(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.config.app_id = "cli_test"
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a", "oc_b"]
    bot._joined_group_names = {"oc_a": "要退的", "oc_b": "留下的"}
    seen: list[tuple] = []

    def delete(request):
        seen.append((request.chat_id, request.member_id_type, list(request.body.id_list)))
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="success",
            data=SimpleNamespace(invalid_id_list=[]),
        )

    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(chat_members=SimpleNamespace(delete=delete)))
    )
    assert bot.leave_groups(["oc_a"]) == ["已退出群 要退的"]
    assert seen == [("oc_a", "app_id", ["cli_test"])]
    assert bot.current_groups() == [("oc_b", "留下的")]


def test_failed_leave_keeps_the_group(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.config.app_id = "cli_test"
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a"]
    bot._joined_group_names = {"oc_a": "要退的"}
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                chat_members=SimpleNamespace(
                    delete=lambda _request: SimpleNamespace(
                        success=lambda: False,
                        code=99991672,
                        msg="denied cli_test",
                        data=None,
                    )
                )
            )
        )
    )
    notes = bot.leave_groups(["oc_a"])
    assert notes == ["退出群失败 要退的: code=99991672 denied cli_***"]
    assert bot.current_groups() == [("oc_a", "要退的")]


def _open_group_topic(bot: FeishuBot, group_id: str = "oc_a") -> None:
    bot.store.upsert(
        "om_topic",
        chat_type="group",
        feishu_chat_id=group_id,
        thread_id="omt_1",
        status="idle",
        workspace="demo-keep",
    )
    bot.store.upsert(
        group_id,
        chat_type="group",
        feishu_chat_id=group_id,
        status="idle",
        workspace="demo-fixed",
    )
    bot.store.set_group_default(group_id, "demo-group-default")
    bot.store.add_group_topic(
        group_id,
        thread_id="omt_1",
        root_id="om_topic",
        conv_id="om_topic",
        chat_type="group",
    )
    bot._remember_thread("om_topic", "omt_1", group_id, "group", since_ms=1)
    bot._topic_roots.add("om_topic")
    bot._topic_root_group["om_topic"] = group_id
    bot._queues["om_topic"] = __import__("collections").deque(["waiting"])


def test_leave_group_closes_its_topics(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.config.app_id = "cli_test"
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a", "oc_b"]
    bot._joined_group_names = {"oc_a": "要退的", "oc_b": "留下的"}
    _open_group_topic(bot)
    cancelled: list[str] = []
    bot.runtime.request_cancel = lambda chat_id, wait=False: cancelled.append(chat_id) or True
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                chat_members=SimpleNamespace(
                    delete=lambda _request: SimpleNamespace(
                        success=lambda: True,
                        code=0,
                        msg="success",
                        data=SimpleNamespace(invalid_id_list=[]),
                    )
                )
            )
        )
    )
    assert bot.leave_groups(["oc_a"]) == ["已退出群 要退的"]
    # 话题上的一轮和群固定对话上的一轮都取消。固定对话的会话记录不动（见下面 status 仍是 idle）。
    assert cancelled == ["om_topic", "oc_a"]
    assert "omt_1" not in bot._thread_conv
    assert "om_topic" not in bot._queues
    assert "om_topic" not in bot._topic_roots
    topic = bot.store.get("om_topic") or {}
    assert topic.get("thread_id") == ""
    assert topic.get("status") == "已退出"
    assert topic.get("workspace") == "demo-keep"
    assert (bot.store.get("oc_a") or {}).get("status") == "idle"
    assert bot.store.get_group_default("oc_a") == "demo-group-default"
    assert bot.store.list_group_topics() == {}
    stamped = topic.get("updated_at")
    bot._close_group_topics("oc_a")
    assert (bot.store.get("om_topic") or {}).get("updated_at") == stamped
    bot._restore_threads()
    assert "omt_1" not in bot._thread_conv
    assert "oc_a" not in bot._known_group_chat_ids()
    assert bot._known_group_chat_ids() == ["oc_b"]


def test_failed_leave_keeps_topics(tmp_path: Path):
    bot = _bot(tmp_path)
    bot.config.app_id = "cli_test"
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a"]
    bot._joined_group_names = {"oc_a": "要退的"}
    _open_group_topic(bot)
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                chat_members=SimpleNamespace(
                    delete=lambda _request: SimpleNamespace(
                        success=lambda: False,
                        code=1,
                        msg="denied",
                        data=None,
                    )
                )
            )
        )
    )
    bot.leave_groups(["oc_a"])
    assert bot._thread_conv["omt_1"] == "om_topic"
    assert (bot.store.get("om_topic") or {}).get("status") == "idle"


def test_bot_deleted_closes_topics_and_refresh_closes_missing_groups(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a"]
    bot._joined_group_names = {"oc_a": "要退的"}
    _open_group_topic(bot)
    bot.store.upsert(
        "om_p2p",
        chat_type="p2p",
        feishu_chat_id="oc_p2p",
        thread_id="omt_p",
        status="idle",
    )
    bot._on_bot_deleted(SimpleNamespace(event=SimpleNamespace(chat_id="oc_a")))
    assert (bot.store.get("om_topic") or {}).get("status") == "已退出"
    assert (bot.store.get("om_p2p") or {}).get("thread_id") == "omt_p"
    bot.store.upsert(
        "om_topic_b",
        chat_type="group",
        feishu_chat_id="oc_b",
        thread_id="omt_b",
        status="idle",
    )
    bot._running = True
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(chat=SimpleNamespace(list=lambda _request: _chat_list([_group("oc_a", "回来了")])))
        )
    )
    assert bot._refresh_joined_groups(bot._lark_client) is True
    assert (bot.store.get("om_topic_b") or {}).get("status") == "已退出"
    assert (bot.store.get("om_p2p") or {}).get("thread_id") == "omt_p"
    bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace()))
    assert bot._refresh_joined_groups(bot._lark_client) is False
    assert (bot.store.get("om_p2p") or {}).get("status") == "idle"


def test_stale_group_list_does_not_restore_a_left_group(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._running = True
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_b"]
    bot._joined_group_names = {"oc_b": "留下的"}
    bot._left_ids = {"oc_a"}
    bot._left_generation = 1

    def list_chat(_request):
        bot._left_generation = 2
        bot._left_ids.add("oc_a")
        return _chat_list([_group("oc_a", "要退的"), _group("oc_b", "留下的")])

    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(chat=SimpleNamespace(list=list_chat)))
    )
    assert bot._refresh_joined_groups(bot._lark_client) is True
    assert bot.current_groups() == [("oc_b", "留下的")]


def test_rejoin_during_refresh_stays_when_response_omits_it(tmp_path: Path):
    bot = _bot(tmp_path)
    bot._running = True
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a", "oc_b"]
    bot._joined_group_names = {"oc_a": "要退的", "oc_b": "留下的"}
    bot._join_seq = 1
    bot._join_token = {"oc_a": 1, "oc_b": 1}

    def list_chat(_request):
        bot._drop_joined_group("oc_a", suppress=True)
        assert bot._remember_joined_group("oc_a")
        return _chat_list([_group("oc_b", "留下的")])

    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(chat=SimpleNamespace(list=list_chat)))
    )
    assert bot._refresh_joined_groups(bot._lark_client) is True
    assert [chat_id for chat_id, _name in bot.current_groups()] == ["oc_b", "oc_a"]


def test_older_group_list_does_not_overwrite_newer_result(tmp_path: Path, monkeypatch):
    import bridge.feishu.topics as topics_mod

    monkeypatch.setattr(topics_mod, "call_feishu", lambda _owner, call: call())
    bot = _bot(tmp_path)
    bot._running = True
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a", "oc_b"]
    bot._joined_group_names = {"oc_a": "要退的", "oc_b": "留下的"}
    bot._join_seq = 1
    bot._join_token = {"oc_a": 1, "oc_b": 1}
    old_in_list = threading.Event()
    newer_done = threading.Event()
    errors: list[BaseException] = []

    def list_old(_request):
        old_in_list.set()
        assert newer_done.wait(3)
        return _chat_list([_group("oc_a", "旧列表"), _group("oc_b", "留下的")])

    def list_new(_request):
        return _chat_list([_group("oc_b", "留下的")])

    old_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(chat=SimpleNamespace(list=list_old)))
    )
    new_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(chat=SimpleNamespace(list=list_new)))
    )

    def run_old() -> None:
        try:
            bot._refresh_joined_groups(old_client)
        except BaseException as exc:
            errors.append(exc)

    def run_new() -> None:
        try:
            assert old_in_list.wait(3)
            bot._drop_joined_group("oc_a", suppress=True)
            bot._refresh_joined_groups(new_client)
        except BaseException as exc:
            errors.append(exc)
        finally:
            newer_done.set()

    old_thread = threading.Thread(target=run_old)
    new_thread = threading.Thread(target=run_new)
    old_thread.start()
    new_thread.start()
    old_thread.join(5)
    new_thread.join(5)
    assert errors == []
    assert [chat_id for chat_id, _name in bot.current_groups()] == ["oc_b"]


def test_chat_list_marks_whether_the_group_is_still_joined(tmp_path: Path):
    from bridge.feishu.group_rows import chat_membership_label

    assert chat_membership_label("p2p", "oc_a", True) == "—"
    assert chat_membership_label("external", "oc_a", False) == "—"
    assert chat_membership_label("group", "", None) == "—"
    assert chat_membership_label("group", "oc_a", None) == "未同步"
    assert chat_membership_label("group", "oc_a", True, "项目群") == "项目群"
    assert chat_membership_label("group", "oc_a", None, "项目群") == "项目群"
    assert chat_membership_label("group", "oc_a", True) == "群名未提供"
    assert chat_membership_label("group", "oc_a", False, "项目群") == "已退群"
    assert chat_membership_label("topic", "oc_old", False) == "已退群"
    bot = _bot(tmp_path)
    assert bot.group_still_joined("oc_a") is None
    bot._joined_groups_ok = True
    bot._joined_group_ids = ["oc_a"]
    assert bot.group_still_joined("oc_a") is True
    assert bot.group_still_joined("oc_old") is False
    # 刚退群、所在群名单还没刷新时，也标成已退群。固定对话的状态不因此改成已退出。
    bot._left_ids.add("oc_a")
    assert bot.group_still_joined("oc_a") is False


def test_history_shows_conversation_owner_and_keeps_the_last_group_name(tmp_path, monkeypatch):
    from bridge.feishu.group_rows import conversation_type, parent_chat_id
    from bridge.ui.window import BridgeApp

    bot = _bot(tmp_path)
    view = BridgeApp.__new__(BridgeApp)
    view.store, view.bot, view.perms = bot.store, bot, bot.perms
    monkeypatch.setattr(bot, "_list_joined_groups", lambda *a, **kw: ([("oc_group", "开发群")], False))
    bot._refresh_joined_groups(None)
    assert view._membership_label("group", "oc_group") == "开发群"
    assert view._history_source("group", "oc_group") == "开发群"
    bot._drop_joined_group("oc_group", suppress=True)
    assert view._history_source("group", "oc_group") == "开发群（已退群）"
    assert view._membership_label("group", "oc_group") == "已退群"
    again = SessionStore(tmp_path)
    assert again.get_group_name("oc_group") == "开发群"
    again.close()
    bot.store.set_chat_peer("oc_direct", "ou_peer")
    monkeypatch.setattr("bridge.ui.window.known_display_names", lambda: {"ou_peer": "同事甲", "ou_other": "同事甲"})
    assert view._history_source("p2p", "oc_direct") == "单聊：同事甲"
    assert view._history_source("external", "") == "本机协作"
    for kind, chat, parent, label in (
        ("group", "oc_group", "", "群聊"), ("group", "om_topic", "oc_group", "群话题"),
        ("p2p", "oc_direct", "oc_direct", "单聊"), ("p2p", "om_topic", "oc_direct", "单聊话题"),
        ("external", "ext_x", "", "外部检查"),
    ):
        item = dict(chat_type=kind, chat_id=chat, feishu_chat_id=parent)
        assert conversation_type(item) == label
        assert parent_chat_id(item) == (parent or (chat if chat.startswith("oc_") else ""))
    bot.store.close()


def test_group_table_uses_current_groups_when_known():
    from bridge.feishu.group_rows import ordered_group_rows

    assert ordered_group_rows(["oc_old"], ["oc_old"], ["oc_old"], None) == [("oc_old", "")]
    assert ordered_group_rows(["oc_old"], ["oc_old"], ["oc_old"], []) == []
    assert ordered_group_rows(
        ["oc_old"],
        ["oc_old"],
        ["oc_old"],
        [("oc_b", "演示开发组"), ("oc_a", "测试组"), ("oc_a", "重复")],
    ) == [("oc_a", "测试组"), ("oc_b", "演示开发组")]


def test_group_poll_discovers_new_group_without_session(tmp_path: Path):
    """只扫已有会话会漏掉新群的第一条 @。不要把所在群列表从补拉里拿掉。"""
    bot = _bot(tmp_path)
    now_ms = int(time.time() * 1000)
    mentioned = _group_item("om_new", now_ms, "新群里的@", mention=True)
    plain = _group_item("om_plain", now_ms - 1000, "新群里随便说的")
    mentioned.chat_id = plain.chat_id = "oc_new"
    chats = [
        SimpleNamespace(chat_id="oc_new", chat_mode="group", chat_status="normal", p2p_target_id=""),
        SimpleNamespace(chat_id="oc_direct", chat_mode="p2p", chat_status="normal", p2p_target_id="ou_user"),
        SimpleNamespace(chat_id="oc_gone", chat_mode="group", chat_status="dissolved", p2p_target_id=""),
    ]
    polled: list[str] = []

    def _messages(request):
        polled.append(str(getattr(request, "container_id", "") or ""))
        if getattr(request, "container_id", "") == "oc_new":
            return _ListResponse([mentioned, plain])
        return _ListResponse([])

    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                chat=SimpleNamespace(
                    list=lambda _request: SimpleNamespace(
                        data=SimpleNamespace(items=chats, has_more=False, page_token=""),
                        code=0,
                        msg="",
                        success=lambda: True,
                    )
                ),
                message=SimpleNamespace(list=_messages),
            )
        )
    )
    seen: list[str] = []

    class _Executor:
        def submit(self, fn, data):
            seen.append(data.event.message.message_id)

    bot._executor = _Executor()
    bot._want_running = True
    bot._running = True
    bot._accept_after_ms = now_ms - 60_000
    bot._bot_open_id = "ou_bot"
    bot._poll_group_once()
    assert polled == ["oc_new"]
    assert seen == ["om_new"]
    assert "oc_new" in bot._known_group_chat_ids()


def test_group_poll_recovers_missed_mention_once(tmp_path: Path):
    bot = _bot(tmp_path)
    now_ms = int(time.time() * 1000)
    plain = _group_item("om_plain", now_ms - 1000, "群里随便说的")
    mentioned = _group_item("om_group", now_ms, "群里漏掉的@", mention=True)
    calls = {"n": 0}

    def _list(_req):
        calls["n"] += 1
        return _ListResponse([mentioned, plain])

    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(list=_list)))
    )
    seen: list[str] = []

    class _Executor:
        def submit(self, fn, data):
            seen.append(data.event.message.message_id)

    bot._executor = _Executor()
    bot._want_running = True
    bot._running = True
    bot._accept_after_ms = now_ms - 60_000
    bot._bot_open_id = "ou_bot"
    bot.store.upsert("oc_p2p", chat_type="p2p", feishu_chat_id="oc_p2p")
    bot.store.upsert("om_topic", chat_type="group", feishu_chat_id="oc_group")
    bot._poll_group_once()
    assert calls["n"] == 1
    assert seen == ["om_group"]
    bot._group_next_poll = 0
    bot._poll_group_once()
    assert seen == ["om_group"]
    assert calls["n"] == 2


def test_group_poll_keeps_topic_followup_without_mention(tmp_path: Path):
    bot = _bot(tmp_path)
    now_ms = int(time.time() * 1000)
    follow = _group_item(
        "om_follow",
        now_ms,
        "话题里接着说",
        thread_id="omt_known",
        root_id="om_root",
    )
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(message=SimpleNamespace(list=lambda _req: _ListResponse([follow])))
        )
    )
    seen: list[str] = []

    class _Executor:
        def submit(self, fn, data):
            seen.append(data.event.message.message_id)

    bot._executor = _Executor()
    bot._want_running = True
    bot._running = True
    bot._accept_after_ms = now_ms - 60_000
    bot._bot_open_id = "ou_bot"
    bot._thread_conv["omt_known"] = "om_root"
    bot.store.upsert("om_root", chat_type="group", feishu_chat_id="oc_group", thread_id="omt_known")
    bot._poll_group_once()
    assert seen == []
    assert bot.store.take_pending_aside("om_root")


def test_group_poll_does_not_replay_after_seen_cache_expires(tmp_path: Path):
    bot = _bot(tmp_path)
    now_ms = int(time.time() * 1000)
    fresh = _group_item("om_missed", now_ms, "漏掉的@", mention=True)
    older = _group_item("om_done", now_ms - 90 * 60 * 1000, "已经答过", mention=True)
    later = _group_item("om_later", now_ms + 1000, "后到的@", mention=True)
    pages = [[fresh, older], [fresh, older], [fresh, older, later]]

    class _List:
        def __init__(self):
            self.calls = 0

        def list(self, _req):
            page = pages[min(self.calls, len(pages) - 1)]
            self.calls += 1
            return _ListResponse(page)

    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_List()))
    )
    seen: list[str] = []

    class _Executor:
        def submit(self, fn, data):
            seen.append(data.event.message.message_id)

    bot._executor = _Executor()
    bot._want_running = True
    bot._running = True
    bot._accept_after_ms = now_ms - 3 * 3600 * 1000
    bot._bot_open_id = "ou_bot"
    bot.store.upsert("oc_group", chat_type="group", feishu_chat_id="oc_group")
    with bot._cache_lock:
        bot._processed_messages["oc_group"]["om_done"] = time.time() - 3700
    bot._poll_group_once()
    assert seen == ["om_missed"]
    with bot._cache_lock:
        bot._processed_messages["oc_group"].clear()
    bot._group_next_poll = 0
    bot._poll_group_once()
    assert seen == ["om_missed"]
    bot._group_next_poll = 0
    bot._poll_group_once()
    assert seen == ["om_missed", "om_later"]


def test_lark_http_session_is_reused_and_capped():
    from types import SimpleNamespace

    from lark_oapi.core.http.transport import Transport
    from lark_oapi.core.model import RequestOption

    from bridge.feishu.http_pool import POOL_MAXSIZE, install_lark_http_session, shared_session

    install_lark_http_session()
    install_lark_http_session()
    session = shared_session()
    adapter = session.get_adapter("https://example.test")
    assert adapter._pool_maxsize == POOL_MAXSIZE
    calls: list[str] = []
    original = session.request

    def fake_request(method, url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=200, headers={}, content=b"{}")

    session.request = fake_request
    try:
        conf = SimpleNamespace(domain="https://example.test", timeout=5, source=None, extra_ua_tags=None)
        req = SimpleNamespace(
            http_method=SimpleNamespace(name="GET"),
            uri="/open-apis/bot/v3/info",
            paths=None,
            body=None,
            headers={},
            queries={},
            token_types=[],
        )
        first = Transport.execute(conf, req, RequestOption())
        second = Transport.execute(conf, req, RequestOption())
        assert first.status_code == 200 and second.status_code == 200
        assert calls == [
            "https://example.test/open-apis/bot/v3/info",
            "https://example.test/open-apis/bot/v3/info",
        ]
    finally:
        session.request = original


_CARD_BODY = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "新增任务！"}, "template": "purple"},
    "body": {
        "elements": [
            {"tag": "markdown", "content": "任务编号：DEMO-1\n负责人：用户甲"},
        ]
    },
}
_CARD_ORIGINAL = json.dumps(_CARD_BODY, ensure_ascii=False)
_CARD_PLACEHOLDER = json.dumps({"text": "请升级至最新版本客户端，以查看内容"}, ensure_ascii=False)


class _MessageResponse:
    def __init__(self, items=None) -> None:
        self.data = SimpleNamespace(items=items or [], has_more=False, page_token="")

    def success(self) -> bool:
        return True


def _card_get_client(calls: list[str], *, fail: bool = False, still_placeholder: bool = False):
    def get(req):
        calls.append(req.card_msg_content_type)
        if fail:
            raise RuntimeError("down")
        if req.card_msg_content_type == "user_card_content" and not still_placeholder:
            content = _CARD_ORIGINAL
        else:
            content = _CARD_PLACEHOLDER
        item = SimpleNamespace(message_id=req.message_id, body=SimpleNamespace(content=content))
        return _MessageResponse([item])

    return SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(get=get))))


def _interactive_event(content: str, message_id: str = "om_card"):
    message = SimpleNamespace(
        message_id=message_id,
        message_type="interactive",
        content=content,
        chat_id="oc_p2p",
        chat_type="p2p",
        root_id="",
        parent_id="",
        thread_id="",
        mentions=[],
    )
    sender = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"))
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender))


def test_card_reads_ask_for_original_json(tmp_path: Path):
    from bridge.feishu.media.history import _page_messages
    from bridge.feishu.media.quotes import _get_quote_messages, _list_thread

    seen: list[str] = []

    def capture(req):
        seen.append(req.card_msg_content_type)
        return _MessageResponse()

    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(get=capture, list=capture)))
    )
    _get_quote_messages(client, "om_1", lambda _msg: None)
    _list_thread(client, "omt_1", lambda _msg: None, limit=1)
    _page_messages(client, "chat", "oc_1", 1)
    bot = _bot(tmp_path)
    bot._load_poll_pages(client, container_id_type="chat", container_id="oc_1", floor_ms=0)
    assert seen == ["user_card_content", "user_card_content", "user_card_content", "user_card_content"]


def test_fill_replaces_placeholder_only_with_original_card_request():
    from bridge.feishu.media.parse import parse_message
    from bridge.feishu.media.quotes import fill_interactive_content

    calls: list[str] = []
    message = SimpleNamespace(message_id="om_card", message_type="interactive", content=_CARD_PLACEHOLDER)
    fill_interactive_content(_card_get_client(calls), message, lambda _msg: None)
    assert calls == ["user_card_content"]
    assert "负责人：用户甲" in parse_message(_interactive_event(message.content)).text

    calls.clear()
    ready = SimpleNamespace(message_id="om_ready", message_type="interactive", content=_CARD_ORIGINAL)
    fill_interactive_content(_card_get_client(calls), ready, lambda _msg: None)
    assert calls == []
    assert ready.content == _CARD_ORIGINAL

    for kwargs in ({"fail": True}, {"still_placeholder": True}):
        calls.clear()
        stuck = SimpleNamespace(message_id="om_stuck", message_type="interactive", content=_CARD_PLACEHOLDER)
        fill_interactive_content(_card_get_client(calls, **kwargs), stuck, lambda _msg: None)
        assert stuck.content == _CARD_PLACEHOLDER
