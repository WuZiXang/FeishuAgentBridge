from types import SimpleNamespace

from bridge.feishu.mentions import (
    apply_mention_keys,
    fit_aside,
    kept_names,
    lookup_mentions,
    mention_entries,
    names_line,
    remember_mentions,
    set_library_path,
    text_for_model,
)
from bridge.feishu.rules import normalize_user_text


def _person(key, name, open_id, kind=""):
    return SimpleNamespace(key=key, name=name, id=open_id, mentioned_type=kind)


def _message(*people):
    return SimpleNamespace(mentions=list(people))


def test_replace_longer_key_first_and_keep_names():
    entries = mention_entries(
        _message(
            _person("@_user_1", "甲", "ou_a"),
            _person("@_user_10", "乙", "ou_b"),
            _person("@_all", "所有人", "", kind="all"),
            _person("@_user_2", "机器人", "cli_app"),
        )
    )
    text = apply_mention_keys("@_user_1 @_user_10 @_all @_user_2", entries, "ou_bot")
    # 别的机器人也换成名字，但和人分开列。
    assert text == "@甲 @乙 @所有人 @机器人"
    assert names_line(entries, "ou_bot") == "本条 @ 到的人：甲、乙；本条 @ 到的其他机器人：机器人"
    assert "甲" in kept_names(entries, "ou_bot")
    assert normalize_user_text("@甲 查一下", kept_names(entries, "ou_bot")) == "@甲 查一下"
    assert normalize_user_text("@同事丁 查一下") == "查一下"


def test_library_updates_same_open_id_and_reports_duplicates(tmp_path):
    set_library_path(tmp_path / "people.json")
    try:
        people = mention_entries(
            _message(
                _person("@_user_1", "用户甲", "ou_a"),
                _person("@_user_2", "用户乙", "ou_b"),
                _person("@_user_3", "用户甲", "ou_c"),
            )
        )
        remember_mentions(people, "ou_bot")
        ambiguous = lookup_mentions(["用户甲"])
        assert "同名未唯一" in ambiguous
        assert "ou_a" in ambiguous and "ou_c" in ambiguous
        renamed = mention_entries(_message(_person("@_user_1", "用户丁", "ou_a")))
        remember_mentions(renamed, "ou_bot")
        assert "ou_a" in lookup_mentions(["用户丁"])
        assert "没有见过" in lookup_mentions(["没有的人"])
        assert "ou_c" in lookup_mentions(["用户甲"])
        assert "同名未唯一" not in lookup_mentions(["用户甲"])
    finally:
        set_library_path(None)


def test_empty_name_does_not_replace_a_known_name(tmp_path):
    set_library_path(tmp_path / "people.json")
    try:
        remember_mentions(mention_entries(_message(_person("@_user_1", "用户甲", "ou_a"))), "")
        remember_mentions(mention_entries(_message(_person("@_user_1", "", "ou_a"))), "")
        assert "ou_a" in lookup_mentions(["用户甲"])
        assert "没有见过" in lookup_mentions(["未命名"])
    finally:
        set_library_path(None)


def test_unreadable_library_is_left_in_place(tmp_path):
    path = tmp_path / "people.json"
    path.write_text("{", encoding="utf-8")
    set_library_path(path)
    try:
        remember_mentions(mention_entries(_message(_person("@_user_1", "用户甲", "ou_a"))), "")
        assert path.read_text(encoding="utf-8") == "{"
    finally:
        set_library_path(None)


def test_known_bot_is_not_stored(tmp_path):
    from bridge.feishu.mentions import note_bot_open_id

    set_library_path(tmp_path / "people.json")
    try:
        remember_mentions(mention_entries(_message(_person("@_user_1", "机器人", "ou_bot"))), "")
        note_bot_open_id("ou_bot")
        assert "没有见过" in lookup_mentions(["机器人"])
        remember_mentions(mention_entries(_message(_person("@_user_1", "机器人", "ou_bot"))), "")
        assert "没有见过" in lookup_mentions(["机器人"])
    finally:
        set_library_path(None)


def test_other_bot_is_named_but_never_stored_or_mentioned(tmp_path):
    from bridge.feishu.mentions import _OTHER_BOTS, is_bot_id
    from bridge.feishu.turn import filter_mention_ids, reply_mention_ids

    set_library_path(tmp_path / "people.json")
    try:
        # 还不知道它是机器人时进过人名库。
        remember_mentions(mention_entries(_message(_person("@_user_2", "ExampleBot", "ou_other_bot"))), "ou_self")
        assert "ou_other_bot" in lookup_mentions(["ExampleBot"])
        entries = mention_entries(
            _message(
                _person("@_user_1", "测试机器人", "ou_self", kind="bot"),
                _person("@_user_2", "ExampleBot", "ou_other_bot", kind="bot"),
            )
        )
        remember_mentions(entries, "ou_self")
        assert text_for_model("@_user_1 新成员加入，欢迎一下他？@_user_2", entries, "ou_self") == (
            "@你 新成员加入，欢迎一下他？@ExampleBot"
        )
        assert names_line(entries, "ou_self") == "本条 @ 到的其他机器人：ExampleBot"
        assert "没有见过" in lookup_mentions(["ExampleBot"])
        assert is_bot_id("ou_other_bot")
        assert filter_mention_ids(["ou_a", "ou_other_bot"]) == (["ou_a"], ["ou_other_bot"])
        assert reply_mention_ids("ou_other_bot", ["ou_a"], include_sender=True) == ["ou_a"]
        assert reply_mention_ids("ou_b", ["ou_a"], include_sender=True) == ["ou_b", "ou_a"]
    finally:
        _OTHER_BOTS.discard("ou_other_bot")
        set_library_path(None)


def test_current_message_keeps_self_mention_as_you(tmp_path):
    entries = mention_entries(
        _message(
            _person("@_user_1", "演示机器人", "ou_self", kind="bot"),
            _person("@_user_2", "甲", "ou_a"),
        )
    )
    assert text_for_model("@_user_1 看看", entries, "ou_self") == "@你 看看"
    assert text_for_model("@_user_1", entries, "ou_self") == "@你"
    assert text_for_model("@_user_2 先说 @_user_1 后说", entries, "ou_self") == "@甲 先说 @你 后说"
    # 正文里手打的「@你」不是飞书提及，句首仍然拿掉。
    assert normalize_user_text("@你 看看") == "看看"
    from bridge.feishu.mentions import (
        _KNOWN_APP_IDS,
        _KNOWN_BOTS,
        note_bot_app_id,
        restore_bot_open_id,
        set_bot_open_id,
    )

    set_library_path(tmp_path / "people.json")
    previous = set_bot_open_id("ou_self")
    note_bot_app_id("cli_self")
    try:
        app_entries = mention_entries(
            _message(SimpleNamespace(key="@_user_1", name="演示机器人", id="cli_self", id_type="app_id"))
        )
        assert text_for_model("@_user_1 明天", app_entries, "ou_self") == "@你 明天"
    finally:
        restore_bot_open_id(previous)
        _KNOWN_APP_IDS.discard("cli_self")
        _KNOWN_BOTS.discard("ou_self")
        set_library_path(None)


def test_self_app_id_is_self_without_accepting_every_cli(tmp_path):
    from bridge.feishu.intake import _recover_unregistered_topic_bot_mention, mentions_bot
    from bridge.feishu.mentions import _KNOWN_APP_IDS, _KNOWN_BOTS, _OTHER_BOTS, is_bot_id, note_bot_app_id, set_bot_open_id, restore_bot_open_id

    set_library_path(tmp_path / "people.json")
    previous = set_bot_open_id("ou_self")
    note_bot_app_id("cli_self")
    try:
        note_bot_app_id("")
        note_bot_app_id("ou_nope")
        assert "ou_nope" not in _KNOWN_APP_IDS
        _OTHER_BOTS.add("cli_self")
        note_bot_app_id("cli_self")
        assert "cli_self" not in _OTHER_BOTS
        remember_mentions(
            mention_entries(_message(_person("@_user_1", "公共机器人", "cli_self", kind="bot"))),
            "ou_self",
        )
        assert "cli_self" not in _OTHER_BOTS
        assert is_bot_id("cli_self")
        assert "没有见过" in lookup_mentions(["公共机器人"])
        self_app = SimpleNamespace(
            mentions=[SimpleNamespace(key="@_user_1", name="公共机器人", id="cli_self", id_type="app_id")],
            content="",
        )
        other_app = SimpleNamespace(
            mentions=[SimpleNamespace(key="@_user_1", name="别的机器人", id="cli_other", id_type="app_id")],
            content="",
        )
        event = SimpleNamespace(
            mentions=[SimpleNamespace(key="@_user_1", name="机器人", id=SimpleNamespace(open_id="ou_self"))],
            content="",
        )
        assert mentions_bot(self_app, "ou_self")
        assert not mentions_bot(other_app, "ou_self")
        assert mentions_bot(event, "ou_self")
        # 机器人身份还没有确认时，不能把对别人的提及当成对自己的提及。
        assert not mentions_bot(SimpleNamespace(mentions=[_person("@_user_1", "甲", "ou_person")], content=""), "")
        recovered = SimpleNamespace(
            chat_type="group",
            thread_id="omt_topic",
            message_id="om_reply",
            root_id="om_root",
            parent_id="om_root",
            mentions=[],
            content="",
        )
        _recover_unregistered_topic_bot_mention(
            recovered,
            {"event": {"message": {"mentions": [{"key": "@_user_1", "id": "cli_self", "name": "公共机器人"}]}}},
            "ou_self",
            known_threads=set(),
            topic_roots=set(),
        )
        assert mentions_bot(recovered, "ou_self")
    finally:
        restore_bot_open_id(previous)
        _KNOWN_APP_IDS.discard("cli_self")
        _OTHER_BOTS.discard("cli_self")
        _OTHER_BOTS.discard("cli_other")
        _KNOWN_BOTS.discard("ou_self")
        set_library_path(None)


def test_aside_stays_one_line_when_body_has_breaks():
    line = fit_aside("ou_sender", "第一行\n|| 不要切", "用户甲", limit=4000)
    assert "\n" not in line
    assert line.endswith(" || 用户甲")
    assert line.split(" || ", 1)[0].endswith("第一行 / 不要切")


def test_unreadable_utf8_library_is_left_in_place(tmp_path):
    path = tmp_path / "people.json"
    path.write_bytes(b"\xff")
    set_library_path(path)
    try:
        remember_mentions(mention_entries(_message(_person("@_user_1", "用户甲", "ou_a"))), "")
        assert path.read_bytes() == b"\xff"
        assert "读不出来" in lookup_mentions(["用户甲"])
    finally:
        set_library_path(None)
    line = fit_aside("ou_sender", "正文" * 3000, "用户甲；用户乙", limit=4000)
    assert line.endswith(" || 用户甲；用户乙")
    assert len(line) <= 4000
