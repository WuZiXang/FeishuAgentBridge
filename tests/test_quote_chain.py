from types import SimpleNamespace

from bridge.feishu.media.parse import Attachment, QuotedTurn
from bridge.feishu.media.quotes import (
    CARD_UNREADABLE,
    fetch_quoted_context,
    prepare_quoted_turns,
    resolve_quote_cursor,
)
from bridge.feishu.topics import aside_for_prompt


def _event(message_id, parent_id="", root_id=""):
    message = SimpleNamespace(
        message_id=message_id,
        parent_id=parent_id,
        root_id=root_id,
        thread_id="",
        quote=None,
        content="",
    )
    return SimpleNamespace(event=SimpleNamespace(message=message, quote=None), _raw_event={})


def test_continuation_follows_quoted_message_chain(monkeypatch, patch_media):
    chain = {
        "om_ask": ("这个数据可靠是不是没有问题", "om_doc", 20),
        "om_doc": ("文档 1标题", "", 10),
    }

    def fake_get(_client, mid, _emit, **kwargs):
        text, parent, created = chain[mid]
        turn = QuotedTurn(message_id=mid, sender="user", text=text, create_time=created)
        next_ids = [parent] if parent else []
        return [(turn, next_ids, "")]

    patch_media("_get_quote_messages", fake_get)
    turns, cursor, _links = fetch_quoted_context(
        object(),
        _event("om_now", parent_id="om_ask", root_id="om_doc"),
        include_history=False,
    )
    assert cursor == {}
    assert [item.message_id for item in turns] == ["om_doc", "om_ask"]
    assert "文档" in turns[0].text


def test_reply_to_root_still_pulls_that_message(monkeypatch, patch_media):
    def fake_get(_client, mid, _emit, **kwargs):
        turn = QuotedTurn(message_id=mid, sender="user", text="问题原文", create_time=1)
        return [(turn, [], "")]

    patch_media("_get_quote_messages", fake_get)
    turns, cursor, _links = fetch_quoted_context(
        object(),
        _event("om_now", parent_id="om_doc", root_id="om_doc"),
        include_history=False,
    )
    assert cursor == {}
    assert [item.message_id for item in turns] == ["om_doc"]


def test_quote_chain_can_continue_past_thirty(monkeypatch, patch_media):
    from bridge.feishu.media.quotes import continue_quote_chain

    chain = {}
    for index in range(1, 35):
        parent = f"om_{index - 1}" if index > 1 else ""
        chain[f"om_{index}"] = (f"text-{index}", parent, index)

    def fake_get(_client, mid, _emit, *, strict=False, **kwargs):
        text, parent, created = chain[mid]
        turn = QuotedTurn(message_id=mid, sender="user", text=text, create_time=created)
        return [(turn, [parent] if parent else [], "")]

    patch_media("_get_quote_messages", fake_get)
    turns, cursor, _links = fetch_quoted_context(
        object(),
        _event("om_now", parent_id="om_34"),
        include_history=False,
    )
    assert len(turns) == 30
    assert cursor.get("ids")
    more, left = continue_quote_chain(object(), cursor)
    assert len(turns) + len(more) == 34
    assert left == {}


def test_continuation_skips_known_parent_and_still_fetches_unknown_root(patch_media):
    calls = []

    def fake_get(_client, mid, _emit, **kwargs):
        calls.append(mid)
        turn = QuotedTurn(message_id=mid, sender="user", text="根消息", create_time=1)
        return [(turn, ["om_parent"], "")]

    patch_media("_get_quote_messages", fake_get)
    turns, cursor, _links = fetch_quoted_context(
        object(),
        _event("om_now", parent_id="om_parent", root_id="om_root"),
        include_history=False,
        known_ids={"om_parent"},
    )
    assert calls == ["om_root"]
    assert cursor == {}
    assert [item.message_id for item in turns] == ["om_root"]


def test_continuation_does_not_request_when_parent_and_root_are_known(patch_media):
    calls = []

    def fake_get(_client, mid, _emit, **kwargs):
        calls.append(mid)
        return []

    patch_media("_get_quote_messages", fake_get)
    turns, cursor, _links = fetch_quoted_context(
        object(),
        _event("om_now", parent_id="om_root", root_id="om_root"),
        include_history=False,
        known_ids={"om_root"},
    )
    assert calls == []
    assert turns == []
    assert cursor == {}


def test_new_chat_does_not_pull_the_quoted_message_topic(patch_media):
    listed = []

    def fake_get(_client, mid, _emit, **kwargs):
        turn = QuotedTurn(message_id=mid, sender="user", text="被引用的那条", create_time=1)
        return [(turn, [], "omt_other")]

    def fake_list(_client, thread_id, _emit, **_kwargs):
        listed.append(thread_id)
        return [], ""

    patch_media("_get_quote_messages", fake_get)
    patch_media("_list_thread", fake_list)
    turns, cursor, _links = fetch_quoted_context(object(), _event("om_now", parent_id="om_quoted"))
    assert [item.message_id for item in turns] == ["om_quoted"]
    assert listed == []
    assert cursor == {}


def test_placeholder_quotes_drop_and_identical_real_messages_both_stay():
    turns = [
        QuotedTurn(message_id="om_card", sender="机器人", text="演示机器人"),
        QuotedTurn(
            message_id="om_up",
            sender="机器人",
            text='请升级至最新版本客户端，以查看内容\n<at user_id=""></at>',
        ),
        QuotedTurn(message_id="om_body", sender="机器人", text="演示机器人\n报告已经生成"),
        QuotedTurn(
            message_id="om_file",
            sender="机器人",
            text="演示机器人",
            attachments=[Attachment(kind="file", key="k")],
        ),
        QuotedTurn(message_id="om_a", sender="甲", text="同样的话"),
        QuotedTurn(message_id="om_b", sender="乙", text="同样的话"),
    ]
    kept, dropped = prepare_quoted_turns(turns, "演示机器人")
    assert dropped == ["om_card", "om_up"]
    assert [(item.message_id, item.text) for item in kept] == [
        ("om_body", "报告已经生成"),
        ("om_file", CARD_UNREADABLE),
        ("om_a", "同样的话"),
        ("om_b", "同样的话"),
    ]


def test_continuation_keeps_unfinished_cursor_when_nothing_new_is_fetched():
    pending = {"ids": ["om_old"]}
    assert resolve_quote_cursor({}, pending, continuing=True) == pending
    assert resolve_quote_cursor({"ids": ["om_new"]}, pending, continuing=True) == {"ids": ["om_new"]}
    assert resolve_quote_cursor({}, pending, continuing=False) == {}
    assert resolve_quote_cursor({}, None, continuing=True) == {}


def test_aside_drops_only_the_current_sender_repeat():
    aside = (
        "【话题里你还没被@的对话，请知晓，不要单独回复这些】\n"
        "ou_me: 我和你的对话有哪些限制?\n"
        "ou_other: 我和你的对话有哪些限制?\n"
        "ou_me: 另一句"
    )
    text = aside_for_prompt(aside, "ou_me", "我和你的对话有哪些限制?")
    assert "ou_me: 我和你的对话有哪些限制?" not in text
    assert "ou_other: 我和你的对话有哪些限制?" in text
    assert "ou_me: 另一句" in text


def test_quote_chain_drops_card_status_words_and_names_the_bot_mention(tmp_path):
    import json as _json
    from types import SimpleNamespace as NS

    from bridge.feishu import mentions
    from bridge.feishu.media.parse import QuotedTurn
    from bridge.feishu.media.quotes import _to_quoted, prepare_quoted_turns

    def turn(text, kind):
        return QuotedTurn(message_id="om_" + str(abs(hash((text, kind)))), sender="x", text=text,
                          attachments=[], create_time=1, message_type=kind, mention_names="")

    kept, _dropped = prepare_quoted_turns(
        [turn("机器人标题\n收到，测试正常。\n已完成", "interactive"), turn("已完成", "text"), turn("这一轮已停止\n已停止", "interactive")],
        "机器人标题",
    )
    # 卡片上的「已完成」去掉；真人打的「已完成」是正文，留着；「已停止」留着。
    assert [item.text for item in kept] == ["收到，测试正常。", "已完成", "这一轮已停止\n已停止"]

    mentions.set_library_path(tmp_path / "mention_users.json")  # 不写本机真实的名字库
    previous = mentions.set_bot_open_id("ou_bot")
    try:
        message = NS(
            message_id="om_q1", msg_type="text", body=NS(content=_json.dumps({"text": "@_user_1 测试 @_user_2 @_user_3"})),
            mentions=[
                NS(key="@_user_1", name="机器人", id="ou_bot"),
                NS(key="@_user_2", name="甲", id="ou_a"),
                NS(key="@_user_3", name="别的机器人", id="cli_other"),
            ],
            create_time="1", parent_id="", root_id="", thread_id="", sender=NS(id="ou_a", sender_type="user"),
        )
        quoted, _next, _thread = _to_quoted(message)
        # 这个机器人写成「@你」，真人和别的机器人都换成名字。自己不进名字行。
        assert quoted.text == "@你 测试 @甲 @别的机器人"
        assert quoted.mention_names == "本条 @ 到的人：甲；本条 @ 到的其他机器人：别的机器人"
    finally:
        mentions._KNOWN_BOTS.discard("ou_bot")
        mentions.restore_bot_open_id(previous)
        mentions.set_library_path(None)


def _release_self(*app_ids: str, open_id: str = "") -> None:
    from bridge.feishu import mentions

    if open_id:
        mentions._KNOWN_BOTS.discard(open_id)
    for app_id in app_ids:
        mentions._KNOWN_APP_IDS.discard(app_id)
        mentions._OTHER_BOTS.discard(app_id)


def test_quote_self_app_id_is_you_and_not_another_bot(tmp_path):
    import json as _json
    from types import SimpleNamespace as NS

    from bridge.feishu import mentions
    from bridge.feishu.media.history import _history_text_and_media
    from bridge.feishu.media.quotes import _to_quoted

    mentions.set_library_path(tmp_path / "mention_users.json")
    previous = mentions.set_bot_open_id("ou_self")
    mentions.note_bot_app_id("cli_self")
    try:
        message = NS(
            message_id="om_qself",
            msg_type="text",
            body=NS(content=_json.dumps({"text": "@_user_10 用例 @_user_1"}, ensure_ascii=False)),
            mentions=[
                NS(key="@_user_10", name="公共机器人", id="cli_self", id_type="app_id"),
                NS(key="@_user_1", name="公共机器人", id="cli_self", id_type="app_id"),
            ],
            create_time="1",
            parent_id="",
            root_id="",
            thread_id="",
            sender=NS(id="ou_a", sender_type="user", sender_name="用户丙"),
        )
        quoted, _next, _thread = _to_quoted(message)
        assert quoted.text == "@你 用例 @你"
        assert quoted.mention_names == ""
        # 当前还没有 ou_ 时也要写成「@你」，不能整段跳过。
        blank = mentions.set_bot_open_id("")
        try:
            again, _next, _thread = _to_quoted(message)
            assert again.text == "@你 用例 @你"
        finally:
            mentions.restore_bot_open_id(blank)

        both = NS(
            message_id="om_qboth",
            msg_type="text",
            body=NS(content=_json.dumps({"text": "@_user_1 用例 @_user_2"})),
            mentions=[
                NS(key="@_user_1", name="公共机器人", id="cli_self", id_type="app_id"),
                NS(key="@_user_2", name="别的机器人", id="cli_other", id_type="app_id"),
            ],
            create_time="1",
            parent_id="",
            root_id="",
            thread_id="",
            sender=NS(id="ou_a", sender_type="user"),
        )
        quoted, _next, _thread = _to_quoted(both)
        assert quoted.text == "@你 用例 @别的机器人"
        assert quoted.mention_names == "本条 @ 到的其他机器人：别的机器人"

        text, _media, names = _history_text_and_media(message)
        assert text == "@你 用例 @你"
        assert "公共机器人" not in text
        assert "其他机器人" not in names
    finally:
        mentions.restore_bot_open_id(previous)
        _release_self("cli_self", "cli_other", open_id="ou_self")
        mentions.set_library_path(None)


def test_unknown_cli_stays_another_bot(tmp_path):
    import json as _json
    from types import SimpleNamespace as NS

    from bridge.feishu import mentions
    from bridge.feishu.media.quotes import _to_quoted

    mentions.set_library_path(tmp_path / "mention_users.json")
    previous = mentions.set_bot_open_id("ou_self")
    try:
        message = NS(
            message_id="om_qother",
            msg_type="text",
            body=NS(content=_json.dumps({"text": "@_user_1 你好"})),
            mentions=[NS(key="@_user_1", name="公共机器人", id="cli_stranger", id_type="app_id")],
            create_time="1",
            parent_id="",
            root_id="",
            thread_id="",
            sender=NS(id="ou_a", sender_type="user"),
        )
        quoted, _next, _thread = _to_quoted(message)
        assert quoted.text == "@公共机器人 你好"
        assert quoted.mention_names == "本条 @ 到的其他机器人：公共机器人"
    finally:
        mentions.restore_bot_open_id(previous)
        _release_self("cli_stranger", open_id="ou_self")
        mentions.set_library_path(None)


def test_continue_quotes_retries_parent_after_transient_error(patch_media):
    import pytest
    from bridge.feishu.media.quotes import continue_quote_chain
    attempts = []
    def get(_client, mid, _emit, *, strict=False, **kwargs):
        assert strict
        attempts.append(mid)
        if len(attempts) == 1:
            raise RuntimeError("temporary")
        return [(QuotedTurn(message_id=mid, sender="user", text="recovered"), [], "")]
    patch_media("_get_quote_messages", get)
    cursor = {"ids": ["om_parent"]}
    with pytest.raises(RuntimeError, match="temporary"):
        continue_quote_chain(object(), cursor)
    turns, nxt = continue_quote_chain(object(), cursor)
    assert [turn.text for turn in turns] == ["recovered"] and not nxt
    assert attempts == ["om_parent", "om_parent"]
