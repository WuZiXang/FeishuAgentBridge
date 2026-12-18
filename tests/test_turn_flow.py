import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridge.config import AppConfig
from bridge.cursor.tools import _interaction_tools
from bridge.feishu import turn as turn_module
from bridge.feishu.bot import FeishuBot
from bridge.store import SessionStore

OWNER = "ou_owner"


class _Runtime:
    started = True

    def __init__(self, reply: str = "回答", error: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self.reply = reply
        self.error = error

    def is_running(self, _chat_id: str) -> bool:
        return False

    def request_cancel(self, _chat_id: str) -> bool:
        return False

    def delete(self, _agent_id: str) -> str:
        return "deleted"

    def send(self, prompt: str, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        if self.error is not None:
            raise self.error
        return {
            "ok": True,
            "created": kwargs.get("agent_id") is None,
            "agent_id": "agent-1",
            "status": "finished",
            "result": self.reply,
            "workspace": str(kwargs.get("workspace")),
            "timed_out": "",
        }


def _bot(tmp_path: Path, runtime: _Runtime, monkeypatch) -> tuple[FeishuBot, dict]:
    config = AppConfig(
        workspace=tmp_path,
        allowed_chat_ids=["oc_group_0001"],
        enabled_backends=["cursor", "codex", "antigravity"],
        model_id="test-model",
        owner_open_ids=[OWNER],
        new_chat_command="/newchat",
    )
    bot = FeishuBot(config, SessionStore(tmp_path), runtime)
    bot._want_running = True
    bot._running = True
    seen: dict = {"cards": [], "patches": [], "replies": [], "delivered": []}
    bot._reply_card = lambda _data, card, quote_user=False, fallback="", running_chat_id="": seen["cards"].append(card) or "om_status"
    bot._patch_post = lambda message_id, text, **kwargs: seen["patches"].append((message_id, text, kwargs.get("running")))
    bot._reply = lambda _data, text, quote_user=False: seen["replies"].append(text) or ""
    bot._deliver_text = lambda _data, text, mention_open_ids=None: seen["delivered"].append(text) or True
    bot._flush_outbox = lambda *_args, **_kwargs: []
    monkeypatch.setattr(turn_module, "inbox_dir", lambda chat_id: tmp_path / "inbox" / chat_id[-6:])
    monkeypatch.setattr(turn_module, "outbox_dir", lambda chat_id: tmp_path / "outbox" / chat_id[-6:])
    return bot, seen


def _event(text: str, *, chat_type: str = "p2p", sender: str = OWNER, thread_id: str = "", root_id: str = ""):
    message = SimpleNamespace(
        chat_type=chat_type,
        chat_id="oc_chat_0001" if chat_type == "p2p" else "oc_group_0001",
        message_id="om_msg_0001",
        message_type="text",
        content=json.dumps({"text": text}, ensure_ascii=False),
        thread_id=thread_id,
        root_id=root_id,
        parent_id="",
        mentions=[],
        create_time=str(int(time.time() * 1000)),
    )
    sender_obj = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=sender))
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender_obj))


def _job(data):
    return {"data": data, "gen": 0, "queued": False, "replay": False, "prompt_override": None, "workspace": None, "fresh_agent": False}


@pytest.mark.real_permissions
def test_owner_p2p_turn_reaches_cursor_and_result_lands_in_card(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    data = _event("你好")
    bot._process_message(_job(data))

    assert len(runtime.calls) == 1
    call = runtime.calls[0]
    assert call["prompt"] == "你好"
    assert call["workspace"] == tmp_path
    assert call["mode"] == "agent"
    context = call["preamble"]
    assert "[飞书对话] 单聊主对话。" in context
    assert f"{OWNER}，角色：管理员。" in context
    assert "只在本轮授权范围修改工作区文件。" in context
    assert "不修改工作区文件。" not in context
    assert str(tmp_path / "inbox") in context

    assert seen["patches"][-1] == ("om_status", "回答", False)
    session = bot.store.get(call["chat_key"])
    assert session["agent_id"] == "agent-1"
    assert session["status"] == "idle"
    assert [item["role"] for item in session["turns"]] == ["user", "assistant"]


@pytest.mark.real_permissions
def test_member_in_group_topic_gets_the_bans_of_his_role(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot.perms.set_user("ou_other", role="成员")
    data = _event("看下这个报错", chat_type="group", sender="ou_other", thread_id="omt_topic_1", root_id="om_root_1")
    bot._process_message(_job(data))

    context = runtime.calls[0]["preamble"]
    assert "群聊话题" in context
    assert "ou_other，角色：成员。" in context
    assert "不修改工作区文件。" in context
    assert "你缺少「回显和说明实现」权限。" in context
    assert "这个问题我不能在这里回答。" not in context
    assert "只在本轮授权范围修改工作区文件。" not in context


@pytest.mark.real_permissions
def test_group_fixed_conversation_is_named_and_rights_follow_the_person(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot.store.set_group_reply_mode("oc_group_0001", "group")
    data = _event("总结一下", chat_type="group", sender=OWNER)
    bot._process_message(_job(data))

    context = runtime.calls[0]["preamble"]
    assert "群的固定对话" in context
    # 权限只看人：管理员在群里和单聊里一样，写权限限于授权工作区。
    assert "只在本轮授权范围修改工作区文件。" in context
    assert "不修改工作区文件。" not in context


@pytest.mark.real_permissions
def test_codex_bound_chat_sends_to_codex_and_switch_starts_fresh(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot._process_message(_job(_event("第一句")))
    first = runtime.calls[0]
    assert first["backend"] == "cursor"
    assert first["agent_id"] is None

    note = bot.bind_chat_agent("oc_chat_0001", backend="codex", model="example-model", effort="high")
    assert "Codex" in note and "新开" in note
    bot._process_message(_job(_event("第二句")))
    second = runtime.calls[1]
    # 之前是 Cursor 的对话号 agent-1。换了后端，旧对话号不能带过去。
    assert second["agent_id"] is None
    assert second["backend"] == "codex"
    assert second["model_id"] == "example-model"
    assert second["effort"] == "high"
    assert "bind_chat" in second["caps"]


@pytest.mark.parametrize(("backend", "expected_fast"), [("cursor", "false"), ("codex", "true")])
def test_turn_uses_the_groups_fast_preference_for_its_backend(tmp_path, monkeypatch, backend, expected_fast):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    data = _event("给这一群单独设置速度", chat_type="group", thread_id="omt_topic_1", root_id="om_root_1")
    group_id = data.event.message.chat_id
    bot.bind_chat_agent(group_id, backend=backend, cursor_fast="false", codex_fast="true")

    saved = SessionStore(tmp_path).get_chat_agent(group_id)
    assert saved["cursor_fast"] == "false" and saved["codex_fast"] == "true"
    bot._process_message(_job(data))
    assert runtime.calls[0]["fast"] == expected_fast


@pytest.mark.real_permissions
@pytest.mark.parametrize("backend,other", [("codex", "cursor"), ("cursor", "codex")])
def test_feishu_fast_tool_targets_only_requested_group_and_backend(tmp_path, monkeypatch, backend, other):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot.config.default_backend = backend
    data = _event("改成 Fast", chat_type="group", thread_id="omt_topic_1", root_id="om_root_1")
    group = data.event.message.chat_id
    original_send = runtime.send
    replies = []
    def send(prompt, **turn):
        tool = _interaction_tools({"gate": turn["gate"], "bind_chat_agent": turn["on_bind_chat_agent"]})["bind_chat_agent"]
        if not replies:
            replies.append(tool.execute({"fast": "true"}, None))
        else:
            for args in ({"fast_backend": other, "fast": "false"}, {"fast": ""},
                         {"fast_backend": other, "fast": "unknown"}, {"fast_backend": "other", "fast": "true"}):
                replies.append(tool.execute(args, None))
        return original_send(prompt, **turn)
    monkeypatch.setattr(runtime, "send", send)
    bot._process_message(_job(data))
    assert "Fast 已设为开启" in replies[0]
    assert ("/newchat" in replies[0]) == (backend == "codex")
    bot._process_message(_job(data))
    assert runtime.calls[-1]["fast"] == "true"
    assert "Fast 已设为关闭" in replies[1] and "Fast 已设为跟随全局" in replies[2]
    assert "没有改" in replies[3] and "没有改" in replies[4]
    assert "已经结束" in runtime.calls[0]["on_bind_chat_agent"]("", "", "", fast="true")
    saved = SessionStore(tmp_path).get_chat_agent(group)
    assert saved["backend"] == "" and saved[f"{backend}_fast"] == "" and saved[f"{other}_fast"] == "false"
    assert bot.store.get_chat_agent("oc_another")[f"{other}_fast"] == ""


def test_switch_after_model_command_before_first_turn_uses_new_backend_model(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot.config.codex_model = "codex-model"
    chat = "oc_chat_0001"
    assert bot._handle_command(_event("/模型 cursor-only"), chat, "model", "cursor-only", None)
    assert bot.store.get(chat)["model_override"] == "cursor-only"
    assert not bot.store.get(chat)["agent_id"]
    bot.bind_chat_agent(chat, backend="codex", fast="true")
    assert bot._agent_summary(bot.store.get(chat), chat) == ("codex", "codex-model")
    bot._process_message(_job(_event("运行")))
    assert runtime.calls[-1]["model_id"] == "codex-model"
    assert not bot.store.get(chat)["model_override"]


def test_backend_change_while_loading_context_applies_next_turn(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot._process_message(_job(_event("第一轮")))
    attach = bot._attach_context
    def switch(*args, **kwargs):
        assert not kwargs["include_history"]
        bot.bind_chat_agent("oc_chat_0001", backend="codex", fast="true")
        return attach(*args, **kwargs)
    monkeypatch.setattr(bot, "_attach_context", switch)
    bot._process_message(_job(_event("续聊")))
    assert runtime.calls[-1]["agent_id"] and runtime.calls[-1].get("backend", "cursor") == "cursor"
    monkeypatch.setattr(bot, "_attach_context", attach)
    bot._process_message(_job(_event("换后端的第一轮")))
    assert runtime.calls[-1]["agent_id"] is None and runtime.calls[-1]["backend"] == "codex"


def test_stopall_keeps_the_conversation_of_the_turn_it_stops(tmp_path, monkeypatch):
    """/stopall 停掉正在跑的一轮后，对话号还在、没被删，下一句接着同一条对话。"""
    import threading

    release = threading.Event()
    entered = threading.Event()

    class _Blocking(_Runtime):
        def __init__(self):
            super().__init__()
            self.deleted = []
            self.running = False

        def is_running(self, _chat_id):
            return self.running

        def request_cancel(self, _chat_id, wait=True):
            release.set()
            return self.running

        def delete(self, agent_id):
            self.deleted.append(agent_id)
            return agent_id

        def send(self, prompt, **kwargs):
            self.calls.append({"prompt": prompt, **kwargs})
            if prompt == "第二句":
                self.running = True
                entered.set()
                release.wait(5)
                self.running = False
                return {"ok": False, "created": False, "agent_id": "agent-1", "status": "cancelled",
                        "result": "", "workspace": str(kwargs.get("workspace")), "timed_out": ""}
            return {"ok": True, "created": kwargs.get("agent_id") is None, "agent_id": "agent-1",
                    "status": "finished", "result": "回答", "workspace": str(kwargs.get("workspace")), "timed_out": ""}

    runtime = _Blocking()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot._mark_status = lambda *_a, **_k: True
    bot._react = lambda *_a, **_k: True
    bot._process_message(_job(_event("第一句")))
    assert bot.store.get("oc_chat_0001")["agent_id"] == "agent-1"

    bot._enqueue("oc_chat_0001", _event("第二句"), None, quiet=True)
    assert entered.wait(5)
    bot._enqueue("oc_chat_0001", _event("第三句"), None, quiet=True)
    bot._enqueue("oc_chat_0001", _event("第四句"), None, quiet=True)
    bot._stop_all(_event("/stopall"), "oc_chat_0001")
    deadline = time.time() + 5
    while "oc_chat_0001" in bot._lane_alive and time.time() < deadline:
        time.sleep(0.02)
    assert "oc_chat_0001" not in bot._lane_alive
    # 排着的两句没有执行。
    assert [call["prompt"] for call in runtime.calls] == ["第一句", "第二句"]
    assert "后面 2 条不再执行" in seen["replies"][-1]
    # 对话没有被删，也没有被标成已关闭。
    assert runtime.deleted == []
    assert not bot.store.is_forgotten("agent-1")
    assert bot.store.get("oc_chat_0001")["agent_id"] == "agent-1"

    bot._process_message(_job(_event("第五句")))
    assert runtime.calls[-1]["prompt"] == "第五句"
    assert runtime.calls[-1]["agent_id"] == "agent-1"


def test_stop_that_arrives_just_before_the_handoff_is_not_lost(tmp_path, monkeypatch):
    """进度卡片已经发出、还没交给模型时来了停止：这一轮不交出去，卡片改成已停止，对话还在。"""
    runtime = _Runtime()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot._process_message(_job(_event("第一句")))
    marks = []
    bot._mark_status = lambda chat_id, text, **kwargs: marks.append((text, kwargs.get("subtitle"))) or True
    original = bot._reply_card

    def card_then_stop(data, card, **kwargs):
        sent = original(data, card, **kwargs)
        bot._halt["oc_chat_0001"] = bot._halt.get("oc_chat_0001", 0) + 1
        return sent

    bot._reply_card = card_then_stop
    bot._process_message({**_job(_event("第二句")), "halt": 0})
    assert [call["prompt"] for call in runtime.calls] == ["第一句"]
    assert marks and marks[-1][1] == "已停止"
    session = bot.store.get("oc_chat_0001")
    assert session["status"] == "idle" and session["agent_id"] == "agent-1"


def test_stopall_drops_a_turn_that_is_still_being_prepared(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    job = {**_job(_event("准备中")), "halt": 0}
    bot._halt["oc_chat_0001"] = 1  # 这一轮排上之后来了 /stopall
    bot._process_message(job)
    assert runtime.calls == []
    # 之后排上的照常执行。
    bot._process_message({**_job(_event("之后的")), "halt": 1})
    assert [call["prompt"] for call in runtime.calls] == ["之后的"]


@pytest.mark.real_permissions
def test_stopall_needs_stop_others_when_someone_elses_message_is_queued(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot.perms.set_user("ou_a", role="成员")
    bot.perms.set_user("ou_b", role="成员", allow=["stop_others"])
    from collections import deque

    bot._queues["oc_group_0001"] = deque([{"data": _event("排着", chat_type="group", sender="ou_x")}])
    mine = _event("/stopall", chat_type="group", sender="ou_a")
    assert bot._queued_by_others(mine, "oc_group_0001")
    assert bot._lacks(mine, "stop_others")
    assert not bot._lacks(_event("/stopall", chat_type="group", sender="ou_b"), "stop_others")
    # 排着的都是自己的，不需要这一项。
    bot._queues["oc_group_0001"] = deque([{"data": _event("排着", chat_type="group", sender="ou_a")}])
    assert not bot._queued_by_others(mine, "oc_group_0001")


def test_each_persons_p2p_is_its_own_conversation_and_remembers_who(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot.perms.set_user("ou_a", role="成员")
    bot.perms.set_user("ou_b", role="成员")
    first = _event("我是甲", sender="ou_a")
    second = _event("我是乙", sender="ou_b")
    second.event.message.chat_id = "oc_chat_0002"
    bot._process_message(_job(first))
    bot._process_message(_job(second))
    keys = [call["chat_key"] for call in runtime.calls]
    assert keys == ["oc_chat_0001", "oc_chat_0002"]
    # 两个人各有各的对话记录、收件箱和发件箱，互相看不到对方的上下文。
    assert [turn["text"] for turn in bot.store.get("oc_chat_0001")["turns"] if turn["role"] == "user"] == ["我是甲"]
    assert [turn["text"] for turn in bot.store.get("oc_chat_0002")["turns"] if turn["role"] == "user"] == ["我是乙"]
    assert "0001" in runtime.calls[0]["preamble"] and "0002" not in runtime.calls[0]["preamble"]
    assert bot.store.get_chat_peer("oc_chat_0001") == "ou_a"
    assert bot.store.get_chat_peer("oc_chat_0002") == "ou_b"
    # 重新读盘后还在；群不记对面是谁。
    assert SessionStore(tmp_path).get_chat_peer("oc_chat_0002") == "ou_b"
    bot._process_message(_job(_event("群里", chat_type="group", sender="ou_a", thread_id="omt_1", root_id="om_r")))
    assert bot.store.get_chat_peer("oc_group_0001") == ""


@pytest.mark.real_permissions
def test_document_read_checks_current_grant_before_returning_content(tmp_path, monkeypatch):
    from bridge.cursor.tools import _interaction_tools
    from bridge.permissions import denied_text

    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot.perms.set_user("ou_test", role="成员")

    def revoke_before_return(_client, _args, _inbox, check, **identity):
        check()
        bot.perms.set_user("ou_test", role="成员", deny=["lark_read"])
        return "private content"

    monkeypatch.setattr(turn_module, "read_feishu_document", revoke_before_return)
    send = runtime.send
    responses = []

    def read_then_reply(prompt, **kwargs):
        tool = _interaction_tools({"gate": kwargs["gate"]})["read_feishu_document"]
        responses.append(tool.execute({}, None))
        return send(prompt, **kwargs)

    runtime.send = read_then_reply
    bot._process_message(_job(_event("读取这份文档", sender="ou_test")))
    assert responses == [denied_text("lark_read")]


@pytest.mark.real_permissions
@pytest.mark.parametrize("role,online,uploaded,remaining", [
    ("成员", True, {"a.TXT"}, {"a.TXT"}),
    ("成员", False, set(), {"a.TXT"}),
    ("二级管理员", True, {"a.TXT", "b.xlsx"}, {"a.TXT", "b.xlsx"}),
    ("开发", True, {"a.TXT", "b.xlsx"}, {"a.TXT", "b.xlsx"}),
])
def test_turn_delivers_only_the_senders_file_types(tmp_path, monkeypatch, role, online, uploaded, remaining):
    from bridge.feishu import outbox

    runtime = _Runtime()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot.perms.set_user("ou_test", role=role)
    folder = tmp_path / "outbox"
    monkeypatch.setattr(turn_module, "outbox_dir", lambda _chat: folder)
    del bot._flush_outbox  # 使用真实的筛选、上传批次和投递流程，只替换飞书接口。
    bot._lark_client = object() if online else None
    delivered = []
    monkeypatch.setattr(outbox, "upload_document", lambda _client, path: path.name)
    bot._send_open_api = lambda _data, kind, payload: delivered.append((kind, json.loads(payload)["file_key"])) or "om_file"
    original_send = runtime.send

    def write_files_then_reply(*args, **kwargs):
        folder.mkdir(exist_ok=True)
        for name in ("a.TXT", "b.xlsx"):
            (folder / name).write_bytes(b"result")
        return original_send(*args, **kwargs)

    runtime.send = write_files_then_reply
    bot._process_message(_job(_event("把结果发回来", sender="ou_test")))
    assert sorted(delivered) == sorted(("file", name) for name in uploaded)
    assert {path.name for path in folder.iterdir()} == remaining
    if role == "成员":
        assert "有 1 个文件没有发出。回传非 TXT 附件缺少「允许所有文件发回」权限。" in seen["replies"]
    if not online:
        assert "a.TXT 未发回飞书：文件发送客户端不可用。" in seen["replies"]


def test_required_mention_failure_never_falls_back_to_another_chat(tmp_path, monkeypatch):
    bot, _seen = _bot(tmp_path, _Runtime(), monkeypatch)
    del bot._deliver_text
    attempts = []

    def reject(data, kind, payload, *, require_original_reply):
        attempts.append((data.event.message.thread_id, require_original_reply))
        raise RuntimeError("原话题不可用")

    bot._send_open_api = reject
    bot._send_chat_post = lambda *a, **kw: pytest.fail("提及投到了群主会话")
    data = _event("通知", chat_type="group", thread_id="omt_test", root_id="om_root")
    assert not bot._deliver_text(data, "完成", mention_open_ids=["ou_target"], require_original_reply=True)
    assert attempts == [("omt_test", True)]


@pytest.mark.real_permissions
@pytest.mark.parametrize("body", ["简短答复", "完整的分析。" * 1500], ids=["short", "long"])
def test_member_reply_stays_text(tmp_path, monkeypatch, body):
    bot, seen = _bot(tmp_path, _Runtime(reply=body), monkeypatch)
    bot._lark_client = object()
    bot.perms.set_user("ou_member", role="成员")
    bot._flush_outbox = lambda *a, **kw: pytest.fail("普通回复产生了附件")
    bot._process_message(_job(_event("帮我分析一下", sender="ou_member")))
    if len(body) > turn_module.RESULT_CARD_CHARS:
        assert seen["delivered"] == [body]
    else:
        assert ("om_status", body, False) in seen["patches"] and not seen["delivered"]


def test_failure_before_cursor_still_tells_the_user(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)

    def broken(*_args, **_kwargs):
        raise RuntimeError("引用拉取失败")

    monkeypatch.setattr(turn_module, "fetch_quoted_context", broken)
    bot._process_message(_job(_event("你好")))

    assert runtime.calls == []
    assert any("处理失败" in text and "引用拉取失败" in text for text in seen["replies"])


def test_failure_inside_cursor_marks_error_and_replies(tmp_path, monkeypatch):
    runtime = _Runtime(error=RuntimeError("bridge 断了"))
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot._process_message(_job(_event("你好")))

    chat_id = runtime.calls[0]["chat_key"]
    assert bot.store.get(chat_id)["status"] == "error"
    assert seen["replies"] == []
    assert any("bridge 断了" in text and running is False for _message_id, text, running in seen["patches"])

def test_list_chat_members_pages_and_remembers_names(tmp_path, monkeypatch):
    from bridge.feishu import mentions

    mentions.set_library_path(tmp_path / "mention_users.json")
    try:
        runtime = _Runtime()
        bot, _seen = _bot(tmp_path, runtime, monkeypatch)
        assert "单聊" in bot._current_chat_members("oc_chat_0001", "p2p")
        assert "还没就绪" in bot._current_chat_members("oc_group_0001", "group")
        pages = {
            "": SimpleNamespace(
                items=[SimpleNamespace(member_id="ou_a", name="甲"), SimpleNamespace(member_id="ou_b", name="")],
                page_token="p2", has_more=True, member_total=3,
            ),
            "p2": SimpleNamespace(
                items=[SimpleNamespace(member_id="ou_c", name="丙"), SimpleNamespace(member_id="ou_a", name="甲")],
                page_token="", has_more=False, member_total=3,
            ),
        }
        asked = []

        def get(request):
            asked.append((request.chat_id, request.member_id_type, request.page_token))
            return SimpleNamespace(success=lambda: True, data=pages[request.page_token or ""], code=0, msg="")

        bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(chat_members=SimpleNamespace(get=get))))
        text = bot._current_chat_members("oc_group_0001", "group")
        assert asked == [("oc_group_0001", "open_id", None), ("oc_group_0001", "open_id", "p2")]
        assert text.startswith("当前群成员 3 人。")
        assert text.splitlines()[1:] == ["甲  ou_a", "未命名  ou_b", "丙  ou_c"]
        assert "ou_c" in mentions.lookup_mentions(["丙"])

        denied = SimpleNamespace(success=lambda: False, data=None, code=99991672, msg="no scope")
        bot._lark_client.im.v1.chat_members.get = lambda _request: denied
        failed = bot._current_chat_members("oc_group_0001", "group")
        assert "99991672" in failed and "不要猜成员" in failed
    finally:
        mentions.set_library_path(None)


def test_aside_is_fenced_off_from_the_question_that_mentions_the_bot(tmp_path, monkeypatch):
    """话题里没 @ 的发言和这一轮 @ 机器人的问题之间有分界，模型不会把问题也当成旁白。"""
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    monkeypatch.setattr(bot, "_take_topic_aside", lambda _chat_id: "【话题里你还没被@的对话，请知晓，不要单独回复这些】\nou_x: 请先隐藏新增的这一项")
    bot.perms.set_user("ou_a", role="成员")
    data = _event("为什么第三次等待两秒", chat_type="group", sender="ou_a", thread_id="omt_topic_1", root_id="om_root_1")
    bot._process_message(_job(data))
    prompt = runtime.calls[0]["prompt"]
    aside, mark, question = prompt.partition(turn_module.ASIDE_END_MARK)
    assert mark and "隐藏新增" in aside
    assert question.strip() == "为什么第三次等待两秒"
    # 没有旁白时不加这一句。
    monkeypatch.setattr(bot, "_take_topic_aside", lambda _chat_id: "")
    bot._process_message(_job(_event("再问一句", chat_type="group", sender="ou_a", thread_id="omt_topic_1", root_id="om_root_1")))
    assert turn_module.ASIDE_END_MARK not in runtime.calls[1]["prompt"]
    assert runtime.calls[1]["prompt"].endswith("再问一句")
    # 单聊不用 @，也没有旁白，不会出现这个标签。
    bot._process_message(_job(_event("单聊里的一句")))
    assert turn_module.ASIDE_END_MARK not in runtime.calls[2]["prompt"]


@pytest.mark.real_permissions
def test_topic_aside_goes_back_when_the_turn_never_reached_the_model(tmp_path, monkeypatch):
    runtime = _Runtime(error=RuntimeError("bridge 没起来"))
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    data = _event("看下这个")
    chat_id = bot._session_id(data)
    bot.store.upsert(chat_id, chat_type="p2p")
    bot.perms.set_user("ou_x", role="成员")
    bot.store.add_pending_aside(chat_id, "ou_x: 之前没 @ 的那句")
    bot._process_message(_job(data))
    assert "之前没 @ 的那句" in runtime.calls[0]["prompt"]
    # 这一轮失败了，旁白放回去，下次 @ 还带上。
    assert bot.store.take_pending_aside(chat_id) == ["ou_x: 之前没 @ 的那句"]

    # 正常结束的一轮带走了就不再留着。
    runtime.error = None
    bot.store.add_pending_aside(chat_id, "ou_x: 第二句")
    bot._process_message(_job(_event("再看下")))
    assert bot.store.take_pending_aside(chat_id) == []
    assert getattr(bot, "_taken_aside", {}) == {}


@pytest.mark.real_permissions
def test_first_turn_after_backend_switch_carries_context_like_a_new_conversation(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    data = _event("接着说")
    chat_id = bot._session_id(data)
    bot.store.upsert(chat_id, chat_type="p2p", agent_id="agent-old")
    bot.store.set_chat_agent("oc_chat_0001", backend="codex")
    seen: dict = {}
    attach = bot._attach_context

    def spy(data, chat_id, message_id, parsed, **kwargs):
        seen.update(kwargs)
        return attach(data, chat_id, message_id, parsed, **kwargs)

    bot._attach_context = spy
    bot._process_message(_job(data))
    # 旧对话是 Cursor 的，群已经换成 Codex：这一句新开，上文按新对话整段带，不按旧对话的已交付账跳过。
    assert seen["include_history"] is True and seen["known_ids"] == set()
    assert runtime.calls[0]["agent_id"] is None and runtime.calls[0]["backend"] == "codex"


@pytest.mark.real_permissions
def test_newchat_landing_during_wrap_up_does_not_write_the_old_agent_into_the_new_chat(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    data = _event("你好")
    chat_id = bot._session_id(data)
    settle = bot.store.settle_delivery

    def settle_then_newchat(conv, held, aside, accepted):
        result = settle(conv, held, aside, accepted)
        if bot._gen.get(chat_id, 0) == 0:
            bot._gen[chat_id] = 1
            bot.store.remove(chat_id)
        return result

    monkeypatch.setattr(bot.store, "settle_delivery", settle_then_newchat)
    bot._process_message(_job(data))
    assert len(runtime.calls) == 1
    # 旧对话号没有被写进新的一代，这一轮的结果也不再发回。
    assert not (bot.store.get(chat_id) or {}).get("agent_id")
    assert bot.store.is_forgotten("agent-1")
    assert seen["patches"] == [] and seen["delivered"] == []


def test_leaving_a_group_also_stops_the_turn_on_its_fixed_conversation(tmp_path, monkeypatch):
    class Runtime(_Runtime):
        def __init__(self):
            super().__init__()
            self.cancelled: list[str] = []

        def request_cancel(self, chat_id, wait=True):
            self.cancelled.append(chat_id)
            return True

    runtime = Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    bot.store.upsert("oc_group_0001", chat_type="group", feishu_chat_id="oc_group_0001", status="running")
    bot._queues["oc_group_0001"] = turn_module.deque([{"data": None}])
    bot._close_group_topics("oc_group_0001")
    assert "oc_group_0001" in runtime.cancelled
    assert "oc_group_0001" not in bot._queues
    # 退群前已经取出、还在准备的那一轮：取消打不中它，靠这次停止在交给模型之前放下。
    preparing = turn_module._Turn(
        data=None, chat_id="oc_group_0001", chat_type="group", message_id="om_1", job_gen=0, queued=False, replay=False, job_halt=0
    )
    assert bot._halted(preparing)
    # 固定对话的会话记录不动，再进群还接着用。
    assert bot.store.get("oc_group_0001")["status"] == "running"


def test_rebinding_the_p2p_main_chat_says_new_topics_follow_it(tmp_path, monkeypatch):
    bot, _seen = _bot(tmp_path, _Runtime(), monkeypatch)
    target = tmp_path / "branch"
    target.mkdir()
    bot.store.upsert("oc_chat_0001", chat_type="p2p", feishu_chat_id="oc_chat_0001")
    with pytest.raises(RuntimeError, match="只能绑定"):
        bot.rebind_workspace("oc_chat_0001", target, chat_type="p2p")
    target = tmp_path
    note = bot.rebind_workspace("oc_chat_0001", target, chat_type="p2p")
    assert "新开的话题沿用这个工作区" in note and "/newchat" in note
    assert "新开的对话仍使用默认工作区" not in note
    # 单聊话题自己换绑，不影响主对话和别的话题，说明不变。
    bot.store.upsert("om_topic_0001", chat_type="p2p", feishu_chat_id="oc_chat_0001")
    assert "新开的对话仍使用默认工作区" in bot.rebind_workspace("om_topic_0001", target, chat_type="p2p")


@pytest.mark.real_permissions
@pytest.mark.parametrize("grants,prepared,fail,expected", [
    ({"send_txt"}, False, False, {"数据.txt"}),
    ({"send_files"}, False, False, {"数据.xlsx", "报告.pdf"}),
    ({"send_files"}, True, False, {"数据.xlsx", "报告.pdf"}),
    ({"send_files"}, True, True, {"报告.pdf"}),
    (set(), False, False, set()),
])
def test_linked_artifacts_delivered_in_current_turn(tmp_path, monkeypatch, grants, prepared, fail, expected):
    from bridge.feishu import outbox

    runtime = _Runtime(reply="结论和明细。\n[数据](/E:/work/数据.xlsx) | [报告](file:///E:/work/报告.pdf)")
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot.perms.set_user("ou_test", role="成员", allow=list(grants), deny=list({"send_txt", "send_files"} - grants))
    folder = tmp_path / "outbox"
    folder.mkdir()
    monkeypatch.setattr(turn_module, "outbox_dir", lambda _chat: folder)
    del bot._flush_outbox
    bot._lark_client = object()
    sent = set()
    monkeypatch.setattr(outbox, "upload_document", lambda _client, path: path.name)

    def send_api(data, kind, payload):
        name = json.loads(payload)["file_key"]
        assert kind == "file" and data.event.message.thread_id == "omt_result"
        if fail and name == "数据.xlsx":
            raise RuntimeError("发送失败")
        sent.add(name)
        return "om_receipt"

    bot._send_open_api = send_api
    send = runtime.send

    def produce(prompt, **kwargs):
        if prepared or runtime.calls:
            for name in (["数据.txt"] if grants == {"send_txt"} else ["数据.xlsx", "报告.pdf"]):
                (folder / name).write_text("分析和详细数据", encoding="utf-8")
        response = send(prompt, **kwargs)
        if len(runtime.calls) == 2 and grants == {"send_txt"}:
            response["result"] = "TXT：数据.txt"
        return response

    runtime.send = produce
    bot._process_message(_job(_event("请发完整数据", sender="ou_test", thread_id="omt_result")))
    assert len(runtime.calls) == (2 if grants and not prepared else 1)
    assert sent == expected
    body = seen["patches"][-1][1]
    assert "结论和明细" in body and "/E:/" not in body
    if expected:
        assert "已发送附件：" + "、".join(sorted(expected)) in body
    if fail or not grants:
        assert "未发送为附件：" in body
        missing = body.partition("未发送为附件：")[2]
        assert "数据.xlsx" in missing
        assert ("报告.pdf" in missing) == (not grants)
        assert ("缺少「允许所有文件发回」权限" in missing) == (not grants)
        assert "允许txt发回" not in missing
    else:
        assert "未发送为附件：" not in body


@pytest.mark.real_permissions
@pytest.mark.parametrize("grants,filenames,stage", [
    (set(), ["a.TXT"], True),
    (set(), ["a.TXT", "b.XLSX", "private.exe"], True),
    ({"send_txt"}, ["private.exe"], True),
    ({"send_txt"}, ["a.TXT"], True),
    ({"send_txt"}, ["a.TXT"], False),
])
def test_attachment_notices_match_file_types_and_actual_failure(tmp_path, monkeypatch, grants, filenames, stage):
    links = " ".join(f"[文件](./{name})" for name in filenames)
    runtime = _Runtime(reply="交付结果 " + links)
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot.perms.set_user("ou_test", role="成员", allow=list(grants), deny=list({"send_txt", "send_files"} - grants))
    folder = tmp_path / "outbox"
    folder.mkdir()
    monkeypatch.setattr(turn_module, "outbox_dir", lambda _: folder)
    del bot._flush_outbox
    bot._lark_client = None
    send = runtime.send

    def produce(prompt, **kwargs):
        if stage:
            for name in filenames:
                (folder / name).write_bytes(b"result")
        return send(prompt, **kwargs)

    runtime.send = produce
    bot._process_message(_job(_event("请把文件发回来", sender="ou_test")))
    notices = "\n".join(seen["replies"])
    receipt = seen["patches"][-1][1]
    for text in (notices, receipt):
        assert ("「允许txt发回」或「允许所有文件发回」任一项即可" in text) == ("a.TXT" in filenames and not grants)
        assert ("非 TXT 附件缺少「允许所有文件发回」权限" in text) == ("b.XLSX" in filenames)
    assert ("未发送为附件：" in receipt) == ("a.TXT" in filenames)
    assert ("文件发送客户端不可用" in notices) == ("a.TXT" in filenames and stage and "send_txt" in grants)
    assert ("格式不支持单独回传" in notices) == ("private.exe" in filenames)
    assert "private.exe" not in notices and "b.XLSX" not in notices


def test_local_source_citation_is_not_an_attachment_request(tmp_path, monkeypatch):
    runtime = _Runtime(reply="见 [项目说明](./README.md)。")
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    bot._process_message(_job(_event("解释这个设置")))
    assert len(runtime.calls) == 1 and seen["patches"][-1][1] == "见 项目说明。"


def test_user_stop_during_packaging_suppresses_reply_and_file(tmp_path, monkeypatch):
    runtime = _Runtime(reply="请查收[报告](./report.pdf)")
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    folder = tmp_path / "outbox"
    folder.mkdir()
    monkeypatch.setattr(turn_module, "outbox_dir", lambda _chat: folder)
    bot._flush_outbox = lambda *a, **kw: pytest.fail("停止后仍然发附件")
    send = runtime.send

    def stop_packaging(prompt, **kwargs):
        if runtime.calls:
            assert kwargs["agent_id"] == "agent-1" and kwargs["tool_names"] == ()
            (folder / "report.pdf").write_bytes(b"draft")
            kwargs["gate"].cancel()
        return send(prompt, **kwargs)

    runtime.send = stop_packaging
    bot._process_message(_job(_event("请发报告")))
    assert len(runtime.calls) == 2
    assert not seen["delivered"] and all("请查收" not in row[1] for row in seen["patches"])


@pytest.mark.parametrize("action", ["stop", "topic", "workspace"])
def test_prepared_file_stays_out_of_cancelled_or_redirected_chat(tmp_path, monkeypatch, action):
    runtime = _Runtime(reply="[报告](./report.pdf)")
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    sent_to = []
    bot._spawn_topic_from_group = lambda *args: sent_to.append("topic")
    bot._settle_agent_rebind = lambda *args: sent_to.append("workspace")
    bot._flush_outbox = lambda *args, **kwargs: pytest.fail("文件发到了原对话")
    folder = tmp_path / "outbox"
    folder.mkdir()
    monkeypatch.setattr(turn_module, "outbox_dir", lambda _: folder)
    send = runtime.send

    def finish(prompt, **kwargs):
        (folder / "report.pdf").write_bytes(b"report")
        if action == "topic":
            bot._pending_new_topic[kwargs["chat_key"]] = "om_root"
        elif action == "workspace":
            bot._pending_rebind[kwargs["chat_key"]] = tmp_path
        else:
            kwargs["gate"].cancel()
        return send(prompt, **kwargs)

    runtime.send = finish
    bot._process_message(_job(_event("请发报告")))
    assert len(runtime.calls) == 1 and not seen["delivered"]
    assert sent_to == ([] if action == "stop" else [action])


@pytest.mark.parametrize("reconnected", [False, True])
def test_offline_immediate_image_reports_once_and_can_still_send_on_reconnect(tmp_path, monkeypatch, reconnected):
    from bridge.feishu import outbox

    runtime = _Runtime()
    bot, seen = _bot(tmp_path, runtime, monkeypatch)
    del bot._flush_outbox
    bot._lark_client = None
    folder = tmp_path / "outbox"
    folder.mkdir()
    monkeypatch.setattr(turn_module, "outbox_dir", lambda _: folder)
    monkeypatch.setattr(outbox, "upload_image", lambda client, path: "img")
    monkeypatch.setattr(outbox, "upload_document", lambda client, path: "file")
    message_types = []
    bot._send_open_api = lambda data, kind, payload: message_types.append(kind) or "om_receipt"
    send = runtime.send

    def produce(prompt, **kwargs):
        (folder / "note.txt").write_text("明细", encoding="utf-8")
        picture = folder / "图.png"
        picture.write_bytes(b"image")
        kwargs["gate"].on_image(str(picture), "")
        assert seen["replies"] == ["图.png 未发回飞书：文件发送客户端不可用。"]
        if reconnected:
            bot._lark_client = object()
        return send(prompt, **kwargs)

    runtime.send = produce
    bot._process_message(_job(_event("请发文件")))
    assert seen["replies"].count("图.png 未发回飞书：文件发送客户端不可用。") == 1
    assert seen["replies"].count("note.txt 未发回飞书：文件发送客户端不可用。") == int(not reconnected)
    assert message_types == (["image", "file"] if reconnected else [])


def test_rich_post_control_preserves_literal_code_and_skips_newchat_cutoff(tmp_path, monkeypatch):
    runtime = _Runtime()
    bot, _seen = _bot(tmp_path, runtime, monkeypatch)
    data = _event("")
    m = data.event.message
    m.message_type = "post"
    m.content = json.dumps({"content": [[{"tag": "code_block", "text": "@_user_1 ／newchat"}]]})
    bot._arm_new_chat_cutoff(data)
    assert not getattr(data, "_new_chat_cutoff_armed", False)
    bot._process_message(_job(data))
    assert "@_user_1 ／newchat" in runtime.calls[0]["prompt"]


def test_aside_retains_rich_file_source_through_first_turn(tmp_path, monkeypatch):
    bot, _seen = _bot(tmp_path, _Runtime(), monkeypatch)
    data = _event("", chat_type="group", thread_id="omt_rich", root_id="om_root")
    message = data.event.message
    message.message_type = "post"
    message.content = json.dumps({"files": [{"file_key": "test_binary", "file_name": "review.xlsx"}]})
    bot._remember_topic_aside(data)
    key = bot._session_id(data)
    line, = bot.store.take_pending_aside(key)
    assert "review.xlsx" in line and "test_binary" not in line
    ref, = bot.store.history_catalog(key)
    assert ref in line
    bot.store.clear_delivered_messages(key, keep_pending=True)
    assert bot.store.history_catalog(key)[ref]["message_id"] == message.message_id


def test_original_path_remains_visible_after_file_visual_validation_fails(tmp_path, monkeypatch):
    from bridge.feishu.media import attachments
    from bridge.feishu.media.parse import Attachment, ParsedMessage

    bot, _ = _bot(tmp_path, _Runtime(), monkeypatch)
    data = _event("")
    chat = data.event.message.chat_id
    mid = data.event.message.message_id
    bot.store.upsert(chat, chat_type="p2p")
    monkeypatch.setattr(attachments, "inbox_dir", lambda _: tmp_path)
    def download(_client, *, dest, **_kwargs):
        dest.write_bytes(b"broken image")
        return dest
    monkeypatch.setattr(attachments, "download_resource", download)
    parsed = ParsedMessage("看原件", [Attachment(kind="file", key="test_key", name="broken.png")])
    bot._attach_context(data, chat, mid, parsed, include_history=False)
    item, = parsed.files
    assert item.local_path and item.error and not parsed.images
    assert item.local_path in attachments.build_prompt(parsed, parsed.text)
