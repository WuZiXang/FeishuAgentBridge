from pathlib import Path
from types import SimpleNamespace

from bridge.config import AppConfig
from bridge.feishu.bot import FeishuBot
from bridge.feishu.intake import should_accept_group_message
from bridge.feishu.topics import conversation_id
from bridge.feishu.rules import parse_command
from bridge.store import SessionStore


def _mention(open_id: str):
    return SimpleNamespace(
        key="@_user_1",
        name="bot",
        mentioned_type="",
        id=SimpleNamespace(open_id=open_id),
    )


def _message(**kwargs):
    base = {
        "chat_type": "group",
        "chat_id": "oc_group",
        "message_id": "om_new",
        "root_id": "",
        "thread_id": "",
        "content": "{}",
        "mentions": [],
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def _is_new_chat(_text: str) -> bool:
    return False


def test_topic_mode_accepts_known_thread_without_mention():
    message = _message(root_id="om_root", thread_id="omt_1")
    assert should_accept_group_message(
        message,
        "ou_bot",
        known_threads={"omt_1"},
        reply_mode="topic",
    )
    root_itself = _message(message_id="om_root", thread_id="omt_1")
    assert not should_accept_group_message(root_itself, "ou_bot", known_threads={"omt_1"}, reply_mode="topic")


def test_group_mode_keeps_explicit_topic_and_ignores_plain_chat():
    from bridge.feishu.sender import outbound_uses_thread

    plain = _message()
    opened = _message(root_id="om_opened", thread_id="omt_opened")
    assert should_accept_group_message(
        opened,
        "ou_bot",
        known_threads={"omt_opened"},
        reply_mode="group",
    )
    assert not should_accept_group_message(plain, "ou_bot", reply_mode="group")
    assert should_accept_group_message(
        _message(mentions=[_mention("ou_bot")]),
        "ou_bot",
        reply_mode="group",
    )
    assert should_accept_group_message(
        _message(mentions=[_mention("ou_other")], root_id="om_opened", thread_id="omt_opened"),
        "ou_bot",
        known_threads={"omt_opened"},
        reply_mode="group",
    )
    assert outbound_uses_thread(chat_type="group", reply_mode="group") is False
    assert outbound_uses_thread(chat_type="group", reply_mode="group", force_topic=True) is True
    assert outbound_uses_thread(chat_type="group", reply_mode="group", in_known_topic=True) is True
    assert outbound_uses_thread(chat_type="group", reply_mode="topic") is True
    assert outbound_uses_thread(chat_type="p2p", reply_mode="group") is False
    assert outbound_uses_thread(chat_type="p2p", reply_mode="topic") is False
    assert outbound_uses_thread(chat_type="p2p", reply_mode="group", force_topic=True) is True
    assert outbound_uses_thread(chat_type="p2p", reply_mode="group", in_known_topic=True) is True
    assert outbound_uses_thread(
        chat_type="p2p",
        reply_mode="group",
        in_known_topic=True,
        conv_id="oc_p2p",
        feishu_chat_id="oc_p2p",
    ) is False
    assert outbound_uses_thread(
        chat_type="p2p",
        reply_mode="group",
        in_known_topic=True,
        conv_id="om_root",
        feishu_chat_id="oc_p2p",
    ) is True
    assert outbound_uses_thread(chat_type="", reply_mode="topic", force_topic=True) is False


def test_group_chat_and_topics_are_separate_conversations():
    plain = _message(message_id="om_new")
    assert conversation_id(plain, {}, reply_mode="group") == "oc_group"
    in_topic = _message(root_id="om_root", thread_id="omt_1", message_id="om_reply")
    assert conversation_id(in_topic, {"omt_1": "om_root"}, reply_mode="group") == "om_root"
    assert conversation_id(in_topic, {"omt_1": "om_root"}, reply_mode="topic") == "om_root"
    assert conversation_id(_message(message_id="om_plain"), {}, reply_mode="topic") == "om_plain"
    quote_of_topic_root = _message(root_id="om_opened", message_id="om_reply")
    assert conversation_id(quote_of_topic_root, {}, reply_mode="group") == "oc_group"
    assert conversation_id(quote_of_topic_root, {}, reply_mode="topic") == "om_reply"
    user_thread = _message(root_id="om_any", thread_id="omt_user", message_id="om_reply")
    assert conversation_id(user_thread, {}, reply_mode="group") == "om_any"
    assert conversation_id(_message(chat_type="p2p", chat_id="oc_p2p"), reply_mode="group") == "oc_p2p"
    assert conversation_id(
        _message(chat_type="p2p", chat_id="oc_p2p", message_id="om_new"),
        reply_mode="topic",
    ) == "oc_p2p"
    p2p_topic = _message(
        chat_type="p2p",
        chat_id="oc_p2p",
        root_id="om_root",
        thread_id="omt_1",
        message_id="om_reply",
    )
    assert conversation_id(p2p_topic, {"omt_1": "om_root"}, reply_mode="topic") == "om_root"
    assert conversation_id(
        _message(chat_type="p2p", chat_id="oc_p2p", root_id="om_opened", message_id="om_reply"),
        {},
        reply_mode="group",
    ) == "oc_p2p"
    assert conversation_id(
        _message(chat_type="p2p", chat_id="oc_p2p", root_id="om_self", message_id="om_self", thread_id="omt_self"),
        {"omt_self": "om_self"},
        reply_mode="group",
    ) == "oc_p2p"
    assert conversation_id(
        _message(chat_type="p2p", chat_id="oc_p2p", root_id="", message_id="om_self", thread_id="omt_self"),
        {"omt_self": "om_self"},
        reply_mode="group",
    ) == "oc_p2p"
    assert conversation_id(
        _message(chat_type="p2p", chat_id="oc_p2p", thread_id="omt_new", message_id="om_x"),
        {},
        reply_mode="group",
    ) == "oc_p2p"


def test_reply_mode_is_not_a_slash_command():
    from bridge.feishu.rules import bare_open_topic_request

    assert parse_command("/群回复", is_new_chat=_is_new_chat) is None
    assert parse_command("改为群里直接回复", is_new_chat=_is_new_chat) is None
    assert parse_command("开一个话题讨论登录", is_new_chat=_is_new_chat) is None
    assert parse_command("/帮助", is_new_chat=_is_new_chat) == ("help", "")
    assert bare_open_topic_request("开个话题")
    assert bare_open_topic_request("开个话题。")
    assert not bare_open_topic_request("开一个话题讨论登录")


def test_reply_mode_does_not_erase_group_workspace(tmp_path: Path):
    store = SessionStore(tmp_path)
    store.set_group_default("oc_group", str(tmp_path / "workspace"))
    store.set_group_reply_mode("oc_group", "group")
    assert store.get_group_default("oc_group") == str(tmp_path / "workspace")
    assert store.get_group_reply_mode("oc_group") == "group"
    store.set_group_default("oc_group", str(tmp_path / "other"))
    assert store.get_group_reply_mode("oc_group") == "group"
    assert store.list_group_reply_modes() == {"oc_group": "group"}
    store.set_group_reply_mode("oc_group", "topic")
    assert store.get_group_reply_mode("oc_group") == "topic"
    assert store.list_group_reply_modes() == {}
    assert store.get_group_default("oc_group") == str(tmp_path / "other")
    store.add_group_topic("oc_group", thread_id="omt_1", root_id="om_root", conv_id="oc_group")
    assert store.list_group_topics()["oc_group"][0]["thread_id"] == "omt_1"
    store.set_group_default("oc_group", str(tmp_path / "workspace"))
    assert store.list_group_topics()["oc_group"][0]["root_id"] == "om_root"
    store.clear_group_topics("oc_group")
    assert store.list_group_topics() == {}
    assert store.get_group_reply_mode("oc_group") == "topic"


def test_p2p_open_topic_splits_a_lane_and_keeps_p2p(tmp_path: Path):
    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    bot.store.set_chat_peer("oc_p2p", "ou_owner")
    bot.store.upsert(
        "oc_p2p",
        chat_type="p2p",
        workspace=str(tmp_path / "custom"),
        mode="ask",
        model_override="m1",
        feishu_chat_id="oc_p2p",
    )
    cancelled: list[str] = []
    bot.runtime.request_cancel = lambda chat_id: cancelled.append(chat_id)
    opened = bot._agent_open_topic("oc_p2p", "oc_p2p", "om_root", "", "p2p")
    assert "新话题" in opened
    assert "主对话" in opened
    assert bot._pending_new_topic["oc_p2p"] == "om_root"
    assert "om_root" in bot._topic_roots
    assert cancelled == ["oc_p2p"]
    assert bot.store.get_group_reply_mode("oc_p2p") == "topic"
    assert "没有改回复方式" in bot._agent_set_reply_mode("oc_p2p", "p2p", "group")

    bot._thread_conv["omt_1"] = "om_root"
    again = bot._agent_open_topic("om_root", "oc_p2p", "om_reply", "omt_1", "p2p")
    assert "已经在单聊话题里" in again

    enqueued: list[dict] = []
    bot._enqueue = lambda *args, **kwargs: enqueued.append({"args": args, "kwargs": kwargs})
    bot._mark_status = lambda *_args, **_kwargs: None
    data = SimpleNamespace(
        event=SimpleNamespace(message=SimpleNamespace(chat_id="oc_p2p", chat_type="p2p"))
    )
    bot._spawn_topic_from_group(data, "oc_p2p", "om_root", "单独开个话题")
    topic = bot.store.get("om_root")
    assert topic["chat_type"] == "p2p"
    assert topic["workspace"] == str(tmp_path / "custom")
    assert topic["mode"] == "ask"
    assert topic["model_override"] == "m1"
    assert topic["feishu_chat_id"] == "oc_p2p"
    assert enqueued[0]["kwargs"]["fresh_agent"] is True
    assert enqueued[0]["args"][0] == "om_root"
    assert bot.store.list_group_topics()["oc_p2p"][0]["chat_type"] == "p2p"
    bot.store.add_group_topic(
        "oc_p2p",
        thread_id="omt_1",
        root_id="om_root",
        conv_id="om_root",
        chat_type="p2p",
    )
    bot.store.remove("om_root")
    bot._conv_meta.clear()
    bot._thread_conv.clear()
    bot._restore_saved_topics("oc_p2p")
    assert bot._conv_meta["om_root"]["chat_type"] == "p2p"
    assert "oc_p2p" not in bot._known_group_chat_ids()


def test_bare_phrase_opens_p2p_topic_without_the_model(tmp_path: Path):
    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    bot.runtime.request_cancel = lambda _chat_id: None
    bot._mark_status = lambda *_args, **_kwargs: None
    opened: list[str] = []
    bot._enqueue = lambda *args, **_kwargs: opened.append(args[0])
    data = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(chat_id="oc_p2p", chat_type="p2p", message_id="om_root", thread_id="")
        )
    )
    assert bot._take_bare_open_topic(data, "oc_p2p", "开个话题")
    assert opened == ["om_root"]
    assert "oc_p2p" not in bot._pending_new_topic
    group = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(chat_id="oc_group", chat_type="group", message_id="om_g", thread_id="")
        )
    )
    assert not bot._take_bare_open_topic(group, "oc_group", "开个话题")


def test_p2p_quote_reply_stays_on_the_main_line(tmp_path: Path):
    from bridge.feishu.rules import message_in_known_topic
    from bridge.feishu.sender import outbound_uses_thread

    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    bot._topic_roots.add("om_first")
    quote = _message(
        chat_type="p2p",
        chat_id="oc_p2p",
        message_id="om_user_reply",
        parent_id="om_bot_result",
        root_id="om_first",
    )
    data = SimpleNamespace(event=SimpleNamespace(message=quote))
    assert bot._stamp_conversation(data) == "oc_p2p"
    assert not message_in_known_topic(quote, known_threads=set(bot._thread_conv), topic_roots=bot._topic_roots)
    assert outbound_uses_thread(
        chat_type="p2p",
        reply_mode="group",
        in_known_topic=False,
        conv_id="oc_p2p",
        feishu_chat_id="oc_p2p",
    ) is False
    assert bot.store.list_group_topics() == {}


def test_group_quote_outside_topic_needs_mention(tmp_path: Path):
    quote = _message(root_id="om_root", message_id="om_quote")
    in_thread = _message(root_id="om_root", thread_id="omt_1", message_id="om_in")
    for mode in ("group", "topic"):
        assert not should_accept_group_message(
            quote, "ou_bot", known_convs={"om_root"}, topic_roots={"om_root"}, reply_mode=mode
        )
        assert should_accept_group_message(
            in_thread, "ou_bot", known_convs={"om_root"}, topic_roots={"om_root"}, reply_mode=mode
        )


def test_p2p_reply_becomes_its_own_topic(tmp_path: Path):
    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    bot.store.set_chat_peer("oc_p2p", "ou_owner")
    bot.store.upsert(
        "oc_p2p",
        chat_type="p2p",
        workspace=str(tmp_path / "workspace"),
        mode="ask",
        model_override="m1",
        feishu_chat_id="oc_p2p",
    )
    plain = SimpleNamespace(
        event=SimpleNamespace(
            message=_message(chat_type="p2p", chat_id="oc_p2p", message_id="om_main", root_id="", thread_id="")
        )
    )
    assert bot._stamp_conversation(plain) == "oc_p2p"
    assert "omt_p2p" not in bot._thread_conv
    rooted = SimpleNamespace(
        event=SimpleNamespace(
            message=_message(
                chat_type="p2p",
                chat_id="oc_p2p",
                message_id="om_main",
                root_id="",
                thread_id="omt_p2p",
            )
        )
    )
    assert bot._stamp_conversation(rooted) == "oc_p2p"
    assert bot._thread_conv["omt_p2p"] == "om_main"
    reply = SimpleNamespace(
        event=SimpleNamespace(
            message=_message(
                chat_type="p2p",
                chat_id="oc_p2p",
                message_id="om_reply",
                root_id="om_main",
                thread_id="omt_p2p",
            )
        )
    )
    assert bot._stamp_conversation(reply) == "om_main"
    assert bot._thread_conv["omt_p2p"] == "om_main"
    assert "om_main" in bot._topic_roots
    topic = bot.store.get("om_main") or {}
    assert topic.get("workspace") == str(tmp_path / "workspace")
    assert topic.get("mode") == "ask"
    assert topic.get("model_override") == "m1"
    saved = bot.store.list_group_topics()["oc_p2p"]
    assert saved[-1]["conv_id"] == "om_main"
    assert saved[-1]["chat_type"] == "p2p"
    again = SimpleNamespace(
        event=SimpleNamespace(
            message=_message(
                chat_type="p2p",
                chat_id="oc_p2p",
                message_id="om_reply2",
                root_id="om_main",
                thread_id="omt_p2p",
            )
        )
    )
    assert bot._stamp_conversation(again) == "om_main"
    assert len(bot.store.list_group_topics()["oc_p2p"]) == 1


def _deliver(bot: FeishuBot, message):
    seen: list[str] = []

    class _Executor:
        def submit(self, fn, data):
            seen.append(getattr(data, "_conv_id", ""))

    bot._executor = _Executor()
    bot._want_running = True
    bot._bot_open_id = "ou_bot"
    sender = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"))
    bot._on_message(SimpleNamespace(event=SimpleNamespace(message=message, sender=sender)))
    return seen


def test_later_topic_at_with_unparsed_open_id_registers_and_starts(tmp_path: Path):
    import json
    import time

    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    message = _message(
        message_id="om_reply",
        root_id="om_root",
        parent_id="om_root",
        thread_id="omt_new",
        message_type="text",
        create_time=str(int(time.time() * 1000)),
        content=json.dumps({"text": "@_user_1 看一下"}),
        mentions=[SimpleNamespace(key="@_user_1", name="bot", id={"open_id": "ou_bot"}, mentioned_type="")],
    )
    assert _deliver(bot, message) == ["om_root"]
    assert bot._thread_conv["omt_new"] == "om_root"


def test_later_topic_at_in_content_registers_and_starts(tmp_path: Path):
    import json
    import time

    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    message = _message(
        message_id="om_reply",
        root_id="om_root",
        parent_id="om_root",
        thread_id="omt_new",
        message_type="text",
        create_time=str(int(time.time() * 1000)),
        content=json.dumps({"text": '<at user_id="ou_bot">bot</at> 看一下'}),
        mentions=[],
    )
    assert _deliver(bot, message) == ["om_root"]
    assert bot._thread_conv["omt_new"] == "om_root"


def test_later_topic_at_in_post_json_registers_and_starts(tmp_path: Path):
    import time

    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    message = _message(
        message_id="om_reply",
        root_id="om_root",
        parent_id="om_root",
        thread_id="omt_new",
        message_type="post",
        create_time=str(int(time.time() * 1000)),
        content='{"zh_cn":{"content":[[{"tag":"at","user_id":"ou_bot","user_name":"bot"},{"tag":"text","text":" 看一下"}]]}}',
        mentions=[],
    )
    assert _deliver(bot, message) == ["om_root"]
    assert bot._thread_conv["omt_new"] == "om_root"


def test_later_topic_at_in_raw_event_registers_and_starts(tmp_path: Path):
    import json
    import time

    from bridge.feishu.media import parse as parse_mod

    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    message = _message(
        message_id="om_reply",
        root_id="om_root",
        parent_id="om_root",
        thread_id="omt_new",
        message_type="text",
        create_time=str(int(time.time() * 1000)),
        content=json.dumps({"text": "看一下"}),
        mentions=[],
    )
    raw = {
        "event": {
            "message": {
                "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "bot"}]
            }
        }
    }
    seen: list[str] = []

    class _Executor:
        def submit(self, fn, data):
            seen.append(getattr(data, "_conv_id", ""))

    bot._executor = _Executor()
    bot._want_running = True
    bot._bot_open_id = "ou_bot"
    parse_mod._RAW_EVENT.payload = raw
    try:
        bot._on_message(
            SimpleNamespace(
                event=SimpleNamespace(
                    message=message,
                    sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner")),
                )
            )
        )
    finally:
        parse_mod._RAW_EVENT.payload = None
    assert seen == ["om_root"]
    assert bot._thread_conv["omt_new"] == "om_root"


def test_unregistered_topic_without_bot_at_stays_quiet(tmp_path: Path):
    import json
    import time

    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    message = _message(
        message_id="om_reply",
        root_id="om_root",
        parent_id="om_root",
        thread_id="omt_new",
        message_type="text",
        create_time=str(int(time.time() * 1000)),
        content=json.dumps({"text": "接着说"}),
        mentions=[],
    )
    assert _deliver(bot, message) == []
    assert "omt_new" not in bot._thread_conv


def test_plain_group_dict_mention_stays_on_the_old_parser(tmp_path: Path):
    import json
    import time

    bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path), SimpleNamespace(started=False, is_running=lambda _chat_id: False))
    message = _message(
        message_id="om_plain",
        message_type="text",
        create_time=str(int(time.time() * 1000)),
        content=json.dumps({"text": "@_user_1 群里"}),
        mentions=[SimpleNamespace(key="@_user_1", name="bot", id={"open_id": "ou_bot"}, mentioned_type="")],
    )
    assert _deliver(bot, message) == []


def test_only_structural_mentions_trigger_top_level_rich_posts(tmp_path):
    import json
    import time

    def deliver(nodes, mid, mentions=None):
        bot = FeishuBot(AppConfig(owner_open_ids=["ou_owner"], allowed_chat_ids=["oc_group"]), SessionStore(tmp_path / mid), SimpleNamespace(started=False, is_running=lambda _: False))
        return _deliver(bot, _message(message_id=mid, message_type="post", create_time=str(int(time.time() * 1000)),
                                      content=json.dumps({"content": [nodes]}), mentions=mentions or []))

    example = {"tag": "code_block", "text": '{"user_id":"ou_bot"} @_all'}
    assert deliver([example], "om_code") == []
    assert deliver([example], "om_code_metadata", [_mention("ou_bot")]) == []
    assert deliver([{"tag": "at", "user_id": "ou_bot"}, example], "om_real_at",
                   [SimpleNamespace(key="@_all", name="所有人", id="all")])
    assert deliver([{"tag": "at", "user_id": "ou_bot"}, example], "om_asked")
    assert deliver([{"tag": "at", "user_id": "all"}, {"tag": "at", "user_id": "ou_bot"}], "om_all") == []
