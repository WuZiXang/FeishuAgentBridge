"""Cursor 本地 bridge 卡死（请求等到超时）时，换一个新的再试。"""

import inspect

import cursor_sdk
import pytest

from bridge.config import AppConfig
from bridge.cursor import runtime as runtime_module
from bridge.cursor.runtime import CursorRuntime, _is_bridge_timeout

TIMEOUT_TEXT = "Bridge request timed out: ReadTimeout: timed out"


def _agent_error(text: str) -> Exception:
    try:
        return cursor_sdk.CursorAgentError(text)
    except TypeError:
        params = list(inspect.signature(cursor_sdk.CursorAgentError.__init__).parameters)[1:]
        return cursor_sdk.CursorAgentError(text, **{name: None for name in params[1:]})


def _runtime(tmp_path, monkeypatch):
    runtime = CursorRuntime(AppConfig(workspace=tmp_path))
    runtime._client = object()
    monkeypatch.setattr(runtime, "_remember_processes", lambda: None)
    return runtime


def test_timeout_text_is_recognised():
    assert _is_bridge_timeout(RuntimeError(TIMEOUT_TEXT))
    assert not _is_bridge_timeout(RuntimeError("not_found: Unknown agent: x"))


def test_send_restarts_a_hung_bridge_once_and_retries(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    opened = []
    recovered = []

    def open_agent(client, *_args, **kwargs):
        opened.append((client, kwargs.get("agent_id")))
        if len(opened) == 1:
            raise _agent_error(TIMEOUT_TEXT)
        raise KeyboardInterrupt("第二次已经用新的 bridge 去开了")

    def recover(reason, own_chat=""):
        recovered.append((reason, own_chat))
        runtime._client = "new-client"
        return True

    monkeypatch.setattr(runtime, "_open_agent", open_agent)
    monkeypatch.setattr(runtime, "_recover_bridge", recover)
    with pytest.raises(KeyboardInterrupt):
        runtime.send("你好", agent_id="agent-1", workspace=tmp_path, chat_key="c1")
    assert recovered == [("打开对话超时", "c1")]
    # 第二次用新的 bridge，按原来的对话号续。
    assert opened[1] == ("new-client", "agent-1")
    assert not runtime.is_running("c1")


def test_send_gives_up_when_the_bridge_cannot_be_restarted(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    opened = []

    def open_agent(*_args, **_kwargs):
        opened.append(1)
        raise _agent_error(TIMEOUT_TEXT)

    monkeypatch.setattr(runtime, "_open_agent", open_agent)
    monkeypatch.setattr(runtime, "_recover_bridge", lambda reason, own_chat="": False)
    with pytest.raises(RuntimeError, match="Bridge request timed out"):
        runtime.send("你好", workspace=tmp_path, chat_key="c1")
    assert len(opened) == 1


def test_recover_waits_while_another_chat_is_running(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(runtime, "start", lambda: started.append(1))
    runtime._runs["other"] = object()
    assert runtime._recover_bridge("打开对话超时", own_chat="c1") is False
    assert started == [] and runtime._client is not None


def test_recover_kills_the_old_bridge_without_closing_handles_one_by_one(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    closed = []

    class _Agent:
        def close(self):
            closed.append("agent")

    class _Client:
        def close(self):
            closed.append("client")

    runtime._client = _Client()
    runtime._bridge_pids = {4321}
    runtime._live_agents["agent-1"] = _Agent()
    killed = []
    monkeypatch.setattr(runtime_module, "bridge_pids_from_client", lambda _client: set())
    monkeypatch.setattr(runtime_module, "kill_tree", lambda pid: killed.append(pid) or [pid])
    monkeypatch.setattr(runtime_module, "sweep_recorded", lambda: [])
    monkeypatch.setattr(runtime_module, "sweep_orphan_mcp", lambda: [])

    def start():
        runtime._client = "new-client"

    monkeypatch.setattr(runtime, "start", start)
    # 这一轮自己登记过的不算「别的对话在跑」。
    runtime._turn_open.add("c1")
    assert runtime._recover_bridge("打开对话超时", own_chat="c1") is True
    assert killed == [4321]
    # 卡死的进程上逐个关句柄只会各等一次超时，所以不关句柄；进程结束之后才关客户端。
    assert closed == ["client"]
    assert runtime._live_agents == {} and runtime._client == "new-client"


def test_delete_on_a_hung_bridge_restarts_before_asking_again(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)

    class _Live:
        def close(self):
            raise RuntimeError(TIMEOUT_TEXT)

    runtime._live_agents["agent-1"] = _Live()
    used = []

    class _Agent:
        @staticmethod
        def delete(agent_id, client=None):
            used.append(client)

    monkeypatch.setattr(cursor_sdk, "Agent", _Agent)

    def recover(reason, own_chat=""):
        runtime._client = "new-client"
        return True

    monkeypatch.setattr(runtime, "_recover_bridge", recover)
    assert runtime.delete("agent-1") == "deleted"
    assert used == ["new-client"]
