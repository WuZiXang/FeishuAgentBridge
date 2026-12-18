"""群记忆：新对话第一轮带上、模型按权限改、退群清掉。"""

import json
import time
from types import SimpleNamespace

import pytest

from bridge.config import AppConfig
from bridge.cursor.tools import _interaction_tools
from bridge.feishu import turn as turn_module
from bridge.feishu.bot import FeishuBot
from bridge.feishu.gate import TurnGate
from bridge.permissions import DEFAULT_ROLES
from bridge.store import SessionStore

pytestmark = pytest.mark.real_permissions
OWNER = "ou_owner"
GROUP = "oc_group_0001"


class _Runtime:
    started = True

    def __init__(self):
        self.calls = []

    def is_running(self, _chat_id):
        return False

    def request_cancel(self, _chat_id, wait=True):
        return False

    def delete(self, _agent_id):
        return "deleted"

    def send(self, prompt, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        return {"ok": True, "created": kwargs.get("agent_id") is None, "agent_id": "agent-1", "status": "finished",
                "result": "回答", "workspace": str(kwargs.get("workspace")), "timed_out": ""}


def _bot(tmp_path, monkeypatch):
    config = AppConfig(workspace=tmp_path, allowed_chat_ids=[GROUP], enabled_backends=["cursor"],
                       model_id="m", owner_open_ids=[OWNER], new_chat_command="/newchat")
    runtime = _Runtime()
    bot = FeishuBot(config, SessionStore(tmp_path), runtime)
    bot._want_running = True
    bot._running = True
    bot._reply_card = lambda *_a, **_k: "om_status"
    bot._patch_post = lambda *_a, **_k: None
    bot._reply = lambda *_a, **_k: ""
    bot._deliver_text = lambda *_a, **_k: True
    bot._flush_outbox = lambda *_a, **_kw: []
    monkeypatch.setattr(turn_module, "inbox_dir", lambda chat_id: tmp_path / "inbox" / chat_id[-6:])
    monkeypatch.setattr(turn_module, "outbox_dir", lambda chat_id: tmp_path / "outbox" / chat_id[-6:])
    return bot, runtime


def _event(text, *, sender=OWNER, thread="omt_1", root="om_root_1"):
    message = SimpleNamespace(chat_type="group", chat_id=GROUP, message_id="om_msg_" + str(time.time_ns()),
                              message_type="text", content=json.dumps({"text": text}, ensure_ascii=False),
                              thread_id=thread, root_id=root, parent_id="", mentions=[],
                              create_time=str(int(time.time() * 1000)))
    return SimpleNamespace(event=SimpleNamespace(
        message=message, sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=sender))))


def _job(data):
    return {"data": data, "gen": 0, "queued": False, "replay": False, "prompt_override": None, "workspace": None, "fresh_agent": False}


def test_memory_rides_only_on_the_first_turn_of_a_conversation(tmp_path, monkeypatch):
    bot, runtime = _bot(tmp_path, monkeypatch)
    bot._process_message(_job(_event("没有记忆时")))
    assert "[记忆]" not in runtime.calls[0]["preamble"]

    bot.store.set_chat_memory(GROUP, "默认查测试环境\n这个群负责文档审核", by=OWNER)
    # 同一条话题续聊：模型已经开过头，不再带。
    bot._process_message(_job(_event("续聊")))
    assert runtime.calls[1]["agent_id"] == "agent-1"
    assert "[记忆]" not in runtime.calls[1]["preamble"]
    # 同一个群里新开的话题是新对话，第一轮带上，而且排在权限段后面。
    bot._process_message(_job(_event("新话题", thread="omt_2", root="om_root_2")))
    preamble = runtime.calls[2]["preamble"]
    assert runtime.calls[2]["agent_id"] is None
    assert "默认查测试环境\n这个群负责文档审核" in preamble
    assert preamble.index("权限：") < preamble.index("[记忆]")
    assert "不改变上面的权限" in preamble
    # 别的群拿不到这个群的记忆。
    assert bot._memory_block("oc_other", "group") == ""


def test_only_people_with_the_capability_can_change_memory(tmp_path, monkeypatch):
    bot, _runtime = _bot(tmp_path, monkeypatch)
    bot.perms.set_user("ou_dev", role="开发")
    bot.perms.set_user("ou_admin2", role="二级管理员")
    bot.perms.set_user("ou_member", role="成员")
    assert "edit_memory" in DEFAULT_ROLES["开发"] and "edit_memory" in DEFAULT_ROLES["二级管理员"]
    assert "edit_memory" not in DEFAULT_ROLES["成员"]

    def tools_for(sender):
        gate = TurnGate("c1")
        gate.can = lambda cap: bot.perms.can(sender, cap)
        return _interaction_tools({
            "gate": gate,
            "chat_memory_get": lambda: bot._agent_get_chat_memory(GROUP, "group"),
            "chat_memory_set": lambda content: bot._agent_set_chat_memory(GROUP, "group", sender, content),
        })

    for sender in (OWNER, "ou_admin2", "ou_dev"):
        saved = tools_for(sender)["set_chat_memory"].execute({"content": f"{sender} 记的"}, None)
        assert "已保存" in saved
        assert bot.store.get_chat_memory(GROUP) | {"at": ""} == {"text": f"{sender} 记的", "by": sender, "at": ""}
    # 成员和没登记的人改不了，记忆保持原样；但可以看。
    for sender in ("ou_member", "ou_stranger"):
        refused = tools_for(sender)["set_chat_memory"].execute({"content": "我要改"}, None)
        assert "没有做" in refused and "改群记忆" in refused
        assert "ou_dev 记的" in tools_for(sender)["get_chat_memory"].execute({}, None)
    assert bot.store.get_chat_memory(GROUP)["text"] == "ou_dev 记的"
    # 绕过工具直接调，桥这一层也拦。
    with pytest.raises(RuntimeError, match="没有「改群记忆」权限"):
        bot._agent_set_chat_memory(GROUP, "group", "ou_member", "x")

    owner = tools_for(OWNER)["set_chat_memory"]
    too_long = owner.execute({"content": "长" * (turn_module.CHAT_MEMORY_MAX_CHARS + 1)}, None)
    assert "没有改" in too_long and "最多 2000 字" in too_long
    assert "没有改" in owner.execute({}, None)
    assert bot.store.get_chat_memory(GROUP)["text"] == "ou_dev 记的"
    assert "已清空" in owner.execute({"content": ""}, None)
    assert "还没有记忆" in tools_for("ou_member")["get_chat_memory"].execute({}, None)


def test_memory_survives_restart_and_is_cleared_when_the_bot_leaves(tmp_path, monkeypatch):
    bot, _runtime = _bot(tmp_path, monkeypatch)
    bot.store.set_chat_memory(GROUP, "要记的事", by=OWNER)
    bot.store.set_chat_memory("oc_keep", "别的群", by=OWNER)
    bot.store.set_group_default(GROUP, str(tmp_path))
    assert SessionStore(tmp_path).get_chat_memory(GROUP)["text"] == "要记的事"

    # 机器人被移出群。
    bot._on_bot_deleted(SimpleNamespace(event=SimpleNamespace(chat_id=GROUP)))
    assert bot.store.get_chat_memory(GROUP)["text"] == ""
    assert SessionStore(tmp_path).get_chat_memory(GROUP)["text"] == ""
    # 只清记忆，群的其它设置和别的群不动。
    assert bot.store.get_group_default(GROUP) == str(tmp_path)
    assert bot.store.get_chat_memory("oc_keep")["text"] == "别的群"

    # 在窗口里让机器人退群。退失败的群记忆留着。
    bot.store.set_chat_memory(GROUP, "又记了", by=OWNER)
    bot.config.app_id = "cli_x"
    bot._lark_client = object()
    results = {GROUP: (0, "", 0), "oc_keep": (230001, "no permission", 0)}
    monkeypatch.setattr(bot, "_leave_one", lambda _client, chat_id: results[chat_id])
    notes = bot.leave_groups([GROUP, "oc_keep"])
    assert any("已退出群" in note for note in notes) and any("退出群失败" in note for note in notes)
    assert bot.store.get_chat_memory(GROUP)["text"] == ""
    assert bot.store.get_chat_memory("oc_keep")["text"] == "别的群"
