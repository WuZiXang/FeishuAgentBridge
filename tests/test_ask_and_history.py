import json
from types import SimpleNamespace

import pytest

from bridge.feishu.media.attachments import expand_merge, materialize_attachments
from bridge.feishu.media.history import _history_record, download_history_media, render_history, render_history_page
from bridge.feishu.media.parse import Attachment, ParsedMessage, _parse_typed_content
from bridge.feishu.media.quotes import _to_quoted
from bridge.feishu.cards import (
    ask_card,
    ask_plain_text,
    later_card,
    later_notice,
    plan_card,
    plan_done_card,
    post_body,
    question_kind,
    summary_card,
)
from bridge.feishu.gate import answers_from_form, is_bare_submit, resolve_ask_text


SPEC = {
    "title": "对齐",
    "questions": [
        {
            "id": "server",
            "prompt": "环境甲还是环境乙",
            "kind": "single",
            "options": [
                {"id": "env_b", "label": "环境乙"},
                {"id": "env_a", "label": "环境甲"},
            ],
        },
        {
            "id": "build",
            "prompt": "分支名、模块名、版本号",
            "kind": "text",
            "placeholder": "demo_1.2.3 ExampleTask 1001",
        },
        {
            "id": "step",
            "prompt": "要做到哪一段",
            "kind": "multiple",
            "options": [
                {"id": "progress", "label": "查进度"},
                {"id": "check", "label": "核对内容"},
                {"id": "make", "label": "整理报告"},
            ],
        },
    ],
}


def test_question_kind_without_options_is_text():
    assert question_kind({"prompt": "写版本号"}) == "text"
    assert question_kind({"kind": "text", "options": [{"id": "a", "label": "假按钮"}]}) == "text"
    assert question_kind(SPEC["questions"][2]) == "multiple"


def test_form_submits_choices_and_text_together():
    result = answers_from_form(
        SPEC,
        {"q0": "o0", "q1": "demo_1.2.3 ExampleTask 1001", "q2": ["o0", "o2"]},
    )
    assert result is not None
    assert result["answers"][0]["selectedOptionIds"] == ["env_b"]
    assert result["answers"][0]["text"] == "环境乙"
    assert result["answers"][1]["text"] == "demo_1.2.3 ExampleTask 1001"
    assert result["answers"][2]["selectedOptionIds"] == ["progress", "make"]
    assert answers_from_form(SPEC, {}) is None


def test_text_default_fills_only_when_the_field_is_missing():
    spec = {
        "questions": [
            {"id": "remark", "prompt": "备注", "kind": "text", "default": "单子标题"},
        ]
    }
    kept = answers_from_form(spec, {})
    assert kept is not None
    assert kept["answers"][0]["text"] == "单子标题"
    cleared = answers_from_form(spec, {"q0": ""})
    assert cleared is not None
    assert cleared["answers"][0]["text"] == ""


def test_allow_later_adds_a_button_outside_the_form():
    card = ask_card({"title": "确认", "allow_later": True, "questions": [{"id": "a", "prompt": "备注", "kind": "text", "default": "标题"}]}, "tok")
    button = card["body"]["elements"][-1]
    assert button["text"]["content"] == "我再想想"
    assert button["behaviors"][0]["value"]["o"] == "later"
    field = card["body"]["elements"][1]["elements"][1]
    assert field["default_value"] == "标题"
    done = later_card({"title": "确认", "intro": "- 分支：a"})
    assert done["body"]["elements"][-1]["content"] == later_notice("p2p")
    group = later_card({"title": "确认"}, "group")
    assert " @ 我" in group["body"]["elements"][-1]["content"]


def test_post_body_mentions_several_people():
    body = json.loads(post_body("已写入", mention_open_ids=["ou_a", "ou_b", "name"]))
    ats = body["zh_cn"]["content"][0]
    assert [item["user_id"] for item in ats] == ["ou_a", "ou_b"]


def test_filter_and_reply_mention_ids():
    from bridge.feishu.turn import filter_mention_ids, reply_mention_ids

    kept, dropped = filter_mention_ids(["ou_a", "名字", "ou_a", "ou_b", "ou_c"], limit=2)
    assert kept == ["ou_a", "ou_b"]
    assert dropped == ["名字", "ou_c"]
    assert reply_mention_ids("ou_asker", ["ou_asker", "ou_b", "bad"], include_sender=True) == ["ou_asker", "ou_b"]
    assert reply_mention_ids("ou_asker", ["ou_b", "ou_c"], include_sender=False) == ["ou_b", "ou_c"]
    many = [f"ou_{index}" for index in range(6)]
    assert reply_mention_ids("ou_asker", many, include_sender=True) == ["ou_asker", *many[:4]]


def test_ask_card_puts_mentions_before_intro():
    spec = {"title": "确认", "intro": "已经确定", "questions": [{"id": "a", "prompt": "备注", "kind": "text"}]}
    card = ask_card(spec, "tok", mention_open_ids=["ou_a", "ou_b"])
    first = card["body"]["elements"][0]["content"]
    assert first == "<at id=ou_a></at> <at id=ou_b></at>"
    plain = ask_card(spec, "tok")
    assert "<at id=" not in plain["body"]["elements"][0]["content"]


def test_set_reply_mentions_caps_at_four_and_ask_rejects_bad_ids():
    from bridge.cursor.tools import _interaction_tools
    from bridge.feishu.gate import TurnGate

    gate = TurnGate("c1")
    slot = {"gate": gate}
    tools = _interaction_tools(slot)
    first = tools["set_reply_mentions"].execute({"mentions": ["ou_1", "ou_2"]}, None)
    assert gate.reply_mentions == ["ou_1", "ou_2"]
    assert "留下：ou_1、ou_2" in first
    assert "等得久的群聊" in first
    second = tools["set_reply_mentions"].execute({"mentions": [f"ou_{index}" for index in range(5)]}, None)
    assert gate.reply_mentions == ["ou_0", "ou_1", "ou_2", "ou_3"]
    assert "没留下：ou_4" in second
    tools["set_reply_mentions"].execute({"mentions": []}, None)
    assert gate.reply_mentions == []
    posted: list[list[str]] = []
    gate.on_post = lambda text, ids: posted.append(list(ids)) or "已发到当前对话。"
    note = tools["post_chat"].execute({"text": "短句", "mentions": "ou_only"}, None)
    assert posted == [["ou_only"]]
    assert "没有 @" not in note
    note = tools["post_chat"].execute(
        {"text": "短句", "mentions": [f"ou_{index}" for index in range(6)]},
        None,
    )
    assert posted[-1] == [f"ou_{index}" for index in range(5)]
    assert "ou_5" in note


def test_plain_reply_numbers_and_lines():
    assert is_bare_submit("提交")
    one = resolve_ask_text({"questions": [SPEC["questions"][2]]}, "123")
    assert one["answers"][0]["selectedOptionIds"] == ["progress", "check", "make"]
    numbered = resolve_ask_text(
        SPEC,
        "1. 环境乙\n2. demo_1.2.3 ExampleTask 1001\n3. 1 3",
    )
    assert numbered["answers"][0]["text"] == "环境乙"
    assert numbered["answers"][1]["text"] == "demo_1.2.3 ExampleTask 1001"
    assert numbered["answers"][2]["selectedOptionIds"] == ["progress", "make"]
    compact = resolve_ask_text(
        {"questions": [SPEC["questions"][0], SPEC["questions"][2]]},
        "12",
    )
    assert compact["answers"][0]["selectedOptionIds"] == ["env_b"]
    assert compact["answers"][1]["selectedOptionIds"] == ["check"]


def test_ask_card_splits_known_lines_from_question_title():
    spec = {
        "title": "确认演示环境示例更新",
        "intro": "- 环境：演示环境\n- 模块：module_a\n- 版本：10",
        "questions": [
            {
                "id": "skill",
                "prompt": "技能 id\n用户只提到重启应用，没有点名技能 id",
                "kind": "text",
                "placeholder": "多个英文逗号分隔，没有就留空",
            }
        ],
    }
    card = ask_card(spec, "tok")
    assert card["body"]["elements"][0]["content"] == "**已经确定，不用改**"
    intro = card["body"]["elements"][1]["content"]
    assert "- 环境：演示环境\n- 模块：module_a\n- 版本：10" == intro
    form = card["body"]["elements"][3]
    markdown = [item for item in form["elements"] if item.get("tag") == "markdown"]
    assert [item["content"] for item in markdown] == [
        "**1. 技能 id**",
        "<font color='grey'>用户只提到重启应用，没有点名技能 id</font>",
    ]
    assert markdown[1]["text_size"] == "notation"
    assert markdown[1]["margin"] == "4px 0px 0px 0px"
    assert markdown[0]["margin"] == "0px 0px 0px 0px"
    note_input = next(item for item in form["elements"] if item.get("tag") == "input")
    assert note_input["margin"] == "8px 0px 0px 0px"
    assert form["vertical_spacing"] == "0px"
    assert "直接打字" not in "".join(item["content"] for item in markdown)
    plain = ask_plain_text(spec)
    assert "- 环境：演示环境" in plain
    assert "1. 技能 id（直接打字）" in plain
    assert "没有点名技能 id" in plain
    done = summary_card(
        spec,
        {
            "answers": [
                {"questionId": "skill", "selectedOptionIds": [], "text": "1001\n1002"},
            ]
        },
    )
    contents = [item["content"] for item in done["body"]["elements"]]
    assert contents == [
        "- 环境：演示环境\n- 模块：module_a\n- 版本：10",
        "**1. 技能 id**",
        "<font color='grey'>用户只提到重启应用，没有点名技能 id</font>",
        "1001\n1002",
    ]
    assert done["header"]["title"]["content"] == "确认演示环境示例更新"
    assert "填完后点下方" not in "".join(contents)
    assert "input" not in str(done)


def test_card_has_one_submit_and_text_input():
    card = ask_card(SPEC, "tok")
    form = card["body"]["elements"][1]
    tags = [item["tag"] for item in form["elements"]]
    assert "input" in tags
    assert "select_static" in tags
    assert "multi_select_static" in tags
    button = form["elements"][-1]
    assert button["text"]["content"] == "提交"
    assert button["form_action_type"] == "submit"
    assert button["behaviors"][0]["value"]["t"] == "tok"
    plain = ask_plain_text(SPEC)
    assert "直接打字" in plain
    assert "demo_1.2.3 ExampleTask 1001" in plain
    done = summary_card(SPEC, answers_from_form(SPEC, {"q0": "o0", "q1": "trunk", "q2": ["o1"]}))
    assert done["header"]["template"] == "green"
    assert done["header"]["title"]["content"] == "对齐"
    contents = [item["content"] for item in done["body"]["elements"]]
    assert contents == [
        "**1. 环境甲还是环境乙**",
        "<font color='grey'>单选</font>",
        "环境乙",
        "**2. 分支名、模块名、版本号**",
        "trunk",
        "**3. 要做到哪一段**",
        "<font color='grey'>可多选</font>",
        "核对内容",
    ]
    assert "button" not in str(done)
    assert "select_static" not in str(done)
    assert "查进度" not in "".join(contents)
    assert "整理报告" not in "".join(contents)


def test_history_marks_me_and_caps_excerpt():
    text = render_history(
        [
            {
                "message_id": "om_b",
                "sender_name": "甲",
                "sender_id": "ou_me",
                "text": "帮我看环境乙",
                "create_ms": 1_700_000_000_000,
                "thread_id": "omt_1",
                "mention_ids": [],
            },
            {
                "message_id": "om_a",
                "sender_name": "乙",
                "sender_id": "ou_other",
                "text": "x" * 200,
                "create_ms": 1_700_000_100_000,
                "thread_id": "",
                "mention_ids": ["ou_me"],
            },
        ],
        sender_open_id="ou_me",
        limit=500,
        truncated=True,
    )
    assert "【与我有关】" in text
    assert "已到读取上限" in text
    assert "上限 500" in text
    assert "x" * 121 not in text


def test_plan_done_card_has_no_buttons():
    spec = {
        "name": "更新前确认版本号",
        "overview": "先等版本号",
        "plan": "只改规则",
        "todos": [{"content": "改入口", "status": "pending"}],
    }
    pending = plan_card(spec, "tok")
    assert pending["schema"] == "2.0"
    buttons = [item for item in pending["body"]["elements"] if item.get("tag") == "button"]
    labels = [item["text"]["content"] for item in buttons]
    assert labels == ["接受", "先不改"]
    assert buttons[0]["behaviors"][0]["value"] == {"t": "tok", "k": "plan", "o": "accept"}
    assert pending["config"]["update_multi"] is True
    done = plan_done_card(spec, "accepted")
    assert done["schema"] == "2.0"
    assert all(item.get("tag") != "button" for item in done["body"]["elements"])
    body = done["body"]["elements"][0]["content"]
    assert "已选择：接受" in body
    assert "回复「接受」" not in body
    assert "只改规则" in body
    assert done["header"]["template"] == "green"
    assert done["header"]["subtitle"]["content"] == "已确认"
    rejected = plan_done_card(spec, "rejected", "用户选择先不改")
    assert rejected["header"]["template"] == "grey"
    assert rejected["header"]["subtitle"]["content"] == "已选择先不改"
    assert "已选择：先不改" in rejected["body"]["elements"][0]["content"]
    assert all(item.get("tag") != "button" for item in rejected["body"]["elements"])


def test_history_records_media_ids_without_downloading():
    text, catalog = render_history_page(
        [
            {
                "message_id": "om_img",
                "sender_name": "甲",
                "sender_id": "ou_me",
                "text": "看这个",
                "media": [{"kind": "image", "key": "img_v2_secret", "name": "img_v2_secret.jpg"}],
                "create_ms": 1_700_000_000_000,
                "thread_id": "",
                "mention_ids": [],
            },
            {
                "message_id": "om_file",
                "sender_name": "乙",
                "sender_id": "ou_other",
                "text": "",
                "media": [{"kind": "file", "key": "file_key_secret", "name": "report.xlsx"}],
                "create_ms": 1_700_000_100_000,
                "thread_id": "",
                "mention_ids": [],
            },
            {
                "message_id": "om_doc",
                "sender_name": "丙",
                "sender_id": "ou_other",
                "text": "[飞书文档]",
                "media": [{"kind": "doc", "key": "doxcn", "name": "说明"}],
                "create_ms": 1_700_000_200_000,
                "thread_id": "",
                "mention_ids": [],
            },
        ],
        sender_open_id="ou_me",
    )
    assert "没有下载" in text
    assert "download_history_media" in text
    assert "看这个 [图片 h1]" in text
    assert "[表格文件 h2 report.xlsx]" in text
    assert "img_v2_secret" not in text
    assert "file_key_secret" not in text
    assert "h3" not in text
    assert catalog["h1"]["message_id"] == "om_img"
    assert catalog["h1"]["key"] == "img_v2_secret"
    assert catalog["h1"]["kind"] == "image"
    assert catalog["h2"]["name"] == "report.xlsx"
    assert set(catalog) == {"h1", "h2"}


def test_image_message_keeps_key_off_the_text():
    class Body:
        content = '{"image_key":"img_v2_abc"}'

    class Sender:
        id = "ou_a"
        sender_name = "甲"

    class Msg:
        deleted = False
        msg_type = "image"
        body = Body()
        message_id = "om_1"
        sender = Sender()
        mentions = []
        thread_id = ""
        create_time = "1700000000000"

    item = _history_record(Msg())
    assert item["text"] == ""
    assert item["media"] == [{"kind": "image", "key": "img_v2_abc", "name": "img_v2_abc.jpg"}]
    text, catalog = render_history_page([item])
    assert "[图片 h1]" in text
    assert "img_v2_abc" not in text
    assert catalog["h1"]["key"] == "img_v2_abc"


def test_download_history_media_only_selected_ids(patch_media):
    catalog = {
        f"h{i}": {
            "message_id": f"om_{i}",
            "kind": "image" if i != 2 else "file",
            "key": f"key_{i}",
            "name": "shot.jpg" if i != 2 else "report.xlsx",
        }
        for i in range(1, 7)
    }
    calls = []

    def fake_download(_client, *, message_id, file_key, resource_type, dest):
        calls.append((message_id, file_key, resource_type, dest.name))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")
        return dest.resolve()

    chat_id = "oc_history_media_test_001"
    patch_media("download_resource", fake_download)
    empty = download_history_media(object(), chat_id, None, ["h1"])
    none = download_history_media(object(), chat_id, {}, ["h1"])
    one = download_history_media(object(), chat_id, catalog, ["h1", "missing"])
    capped = download_history_media(object(), chat_id, catalog, [f"h{i}" for i in range(1, 7)])
    assert "先调用 read_group_messages" in empty
    assert "这次历史里没有可下载的图片或附件" in none
    assert "已下载" in one
    assert "h1 图片" in one
    assert "没有这个编号" in one
    assert "missing" in one
    assert [item[1] for item in calls[:1]] == ["key_1"]
    assert calls[0][2] == "image"
    assert "inbox" in one and "history" in one
    assert "FeishuCursor" not in one
    assert "发件箱" in one
    assert len(calls) == 6
    assert calls[2][:3] == ("om_2", "key_2", "file")
    assert "一次最多 5 个" in capped
    assert "h6" in capped
    assert "key_6" not in [item[1] for item in calls]


def _api_message(mid, msg_type, content, sender="甲"):
    raw = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return SimpleNamespace(
        message_id=mid,
        msg_type=msg_type,
        body=SimpleNamespace(content=raw),
        sender=SimpleNamespace(sender_name=sender, sender_type="user", id="ou_x"),
        create_time="1700000000000",
        deleted=False,
        parent_id="",
        root_id="",
        upper_message_id="",
        quote=None,
        thread_id="",
        mentions=[],
    )


def test_post_keeps_code_block_emotion_and_unknown_text():
    parsed = _parse_typed_content(
        "post",
        {
            "content": [
                [{"tag": "text", "text": "正文示例"}],
                [{"tag": "code_block", "language": "LUA", "text": "local a = 1\nfunction hidden()\nend"}],
                [{"tag": "emotion", "emoji_type": "SMILE"}, {"tag": "note", "text": "旁注"}],
            ]
        },
        "om_code",
        strict=True,
    )
    assert "正文示例" in parsed.text
    assert "function hidden()" in parsed.text
    assert "```LUA" in parsed.text
    assert "[表情 SMILE]" in parsed.text
    assert "旁注" in parsed.text


def test_post_with_separate_files_reaches_prompt_and_history(tmp_path, monkeypatch):
    from bridge.feishu.media import attachments
    from bridge.feishu.media.parse import parse_message

    mid = "om_example"
    body = {"content": [[{"tag": "text", "text": "看看附件"}]],
            "files": [{"file_key": "example_key", "file_name": "example.xlsx", "is_folder": False}]}
    event = SimpleNamespace(event=SimpleNamespace(message=SimpleNamespace(
        message_id=mid, message_type="post", content=json.dumps(body))))
    parsed = parse_message(event)
    calls = []

    def download(client, *, message_id, file_key, resource_type, dest):
        calls.append((message_id, file_key, resource_type))
        dest.write_bytes(b"sample-workbook-payload")
        return dest

    monkeypatch.setattr(attachments, "inbox_dir", lambda _: tmp_path)
    monkeypatch.setattr(attachments, "download_resource", download)
    materialize_attachments(object(), chat_id="oc_example", message_id=mid, parsed=parsed)
    assert calls == [(mid, "example_key", "file")]
    prompt = attachments.build_prompt(parsed, parsed.text)
    assert "看看附件" in prompt and "[表格文件] example.xlsx" in prompt
    assert parsed.files[0].local_path in prompt and "sample-workbook-payload" not in prompt

    message = _api_message(mid, "post", body)
    assert _history_record(message)["media"] == [{"kind": "file", "key": "example_key", "name": "example.xlsx"}]
    assert _to_quoted(message)[0].attachments[0].source_message_id == mid


def test_post_file_keys_deduplicate_across_inline_and_localized_files():
    inline = [{"tag": "file", "file_key": "k1"}, {"tag": "img", "image_key": "img"}]
    files = [{"file_key": "k1", "file_name": "book.xlsx"}, {"file_key": "k2", "file_name": "book.xlsx"}]
    body = {"post": {"zh_cn": {"content": [inline], "files": files}}, "files": files}
    result = _parse_typed_content("post", body, "om_example", strict=True)
    assert [(item.kind, item.key, item.name) for item in result.attachments] == [
        ("file", "k1", "book.xlsx"), ("image", "img", "img.jpg"), ("file", "k2", "book.xlsx"),
    ]


def test_post_keeps_later_inline_filename_when_files_field_is_malformed():
    body = {"content": [[{"tag": "text", "text": "附件"},
                         {"tag": "file", "file_key": "k"},
                         {"tag": "file", "file_key": "k", "file_name": "example.xlsx"}]], "files": 1}
    parsed = _parse_typed_content("post", body, "om_example", strict=True)
    assert parsed.text == "附件[文件：example.xlsx][文件：example.xlsx]"
    assert [(item.key, item.name) for item in parsed.attachments] == [("k", "example.xlsx")]


def test_history_marks_code_block_without_the_rest_of_the_code():
    message = _api_message(
        "om_code",
        "post",
        {"content": [[{"tag": "text", "text": "正文示例"}], [{"tag": "code_block", "language": "LUA", "text": "local a = 1\nfunction hidden()\nend"}]]},
    )
    item = _history_record(message)
    assert "function hidden" not in item["text"]
    assert "local a = 1" in item["text"]
    assert item["media"][-1]["kind"] == "detail"
    text, catalog = render_history_page([item])
    assert "[代码块 h1]" in text
    assert "function hidden" not in text
    assert catalog["h1"]["message_id"] == "om_code"
    assert catalog["h1"]["kind"] == "detail"


def test_history_marks_merge_forward():
    item = _history_record(_api_message("om_merge", "merge_forward", {"content": "Merged and Forwarded Message"}))
    assert item["text"] == "[合并转发]"
    assert "Merged and Forwarded Message" not in item["text"]
    text, catalog = render_history_page([item])
    assert "[合并转发 h1]" in text
    assert catalog["h1"]["kind"] == "merge"
    assert catalog["h1"]["message_id"] == "om_merge"


def test_nested_merge_expands_inner_code_and_stops_at_depth(monkeypatch, patch_media):
    leaf = {
        "content": [
            [{"tag": "text", "text": "看这段"}],
            [{"tag": "code_block", "language": "LUA", "text": "local a = 1\nfunction hidden()\nend"}],
            [{"tag": "img", "image_key": "img_v2_inside"}],
        ]
    }
    store = {
        "om_outer": [_api_message("om_inner", "merge_forward", "{}", sender="甲")],
        "om_inner": [_api_message("om_leaf", "post", leaf, sender="乙")],
    }
    calls = []

    def fake_get(_client, mid, _emit, *, strict=False):
        calls.append(mid)
        return [_to_quoted(item) for item in store.get(mid, [])]

    patch_media("merged_turns", fake_get)
    text, attachments, resume = expand_merge(object(), "om_outer", lambda _msg: None)
    assert resume == {}
    assert "function hidden()" in text
    assert "看这段" in text
    assert "乙" in text
    assert [item.key for item in attachments] == ["img_v2_inside"]
    assert calls == ["om_outer", "om_inner"]

    deep = {}
    for index in range(5):
        child = f"om_d{index + 1}"
        deep[f"om_d{index}"] = [_api_message(child, "merge_forward", "{}")]
    deep["om_d5"] = [_api_message("om_secret", "post", {"content": [[{"tag": "text", "text": "SHOULD_NOT"}]]})]

    def fake_deep(_client, mid, _emit, *, strict=False):
        return [_to_quoted(item) for item in deep.get(mid, [])]

    patch_media("merged_turns", fake_deep)
    limited, _attachments, resume = expand_merge(object(), "om_d0", lambda _msg: None)
    assert "留到下一页" in limited
    assert "om_d4" in resume["queue"]
    assert "SHOULD_NOT" not in limited
    again, _again_files, again_resume = expand_merge(object(), "om_d4", lambda _msg: None, resume=resume)
    assert "SHOULD_NOT" in again
    assert again_resume == {}


def test_download_history_reads_code_and_nested_merge(monkeypatch, tmp_path, patch_media):
    leaf = {
        "content": [
            [{"tag": "code_block", "language": "LUA", "text": "local a = 1\nfunction hidden()\nend"}],
            [{"tag": "img", "image_key": "img_v2_inside"}],
        ]
    }
    store = {
        "om_code": [_api_message("om_code", "post", {"content": [[{"tag": "code_block", "language": "LUA", "text": "local a = 1\nfunction hidden()\nend"}]]})],
        "om_outer": [_api_message("om_inner", "merge_forward", "{}")],
        "om_inner": [_api_message("om_leaf", "post", leaf, sender="乙")],
    }

    def fake_get(_client, mid, _emit, *, strict=False):
        return [_to_quoted(item) for item in store.get(mid, [])]

    def fake_download(_client, *, message_id, file_key, resource_type, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")
        return dest.resolve()

    patch_media("merged_turns", fake_get)
    patch_media("_get_quote_messages", lambda client, mid, emit, **kwargs: fake_get(client, mid, emit))
    patch_media("download_resource", fake_download)
    patch_media("history_temp_dir", lambda _chat: tmp_path)
    catalog = {
        "h1": {"message_id": "om_code", "kind": "detail", "key": "om_code", "name": "代码块"},
        "h2": {"message_id": "om_outer", "kind": "merge", "key": "om_outer", "name": "合并转发"},
    }
    result = download_history_media(object(), "oc_nested", catalog, ["h1", "h2"])
    assert "function hidden()" in result
    assert "img_v2_inside" in result
    assert "发件箱" in result
    assert (tmp_path / "h1_code.md").read_text(encoding="utf-8").count("function hidden()") == 1
    assert "function hidden()" in (tmp_path / "h2_merge.md").read_text(encoding="utf-8")


def test_deferred_merge_and_old_file_have_no_initial_content(tmp_path, patch_media):
    from bridge.feishu.media.attachments import build_prompt
    patch_media("inbox_dir", lambda _: tmp_path)
    def unexpected(*args, **kwargs):
        pytest.fail("initial input fetched old content")
    patch_media("merged_turns", unexpected)
    patch_media("download_resource", unexpected)
    parsed = ParsedMessage(text="", attachments=[
        Attachment(kind="merge", key="om_outer", deferred_ref="h-merge"),
        Attachment(kind="file", name="old.xlsx", key="file_test", deferred_ref="h-file")])
    materialize_attachments(object(), chat_id="oc_merge", message_id="om_now", parsed=parsed)
    prompt = build_prompt(parsed, "")
    assert "h-merge" in prompt and "old.xlsx" in prompt and not list(tmp_path.iterdir())


def test_history_page_can_continue(monkeypatch, patch_media):
    from bridge.feishu.media.history import fetch_chat_history

    pages = {
        "": ([_api_message("om_new", "text", {"text": "新的"})], "older"),
        "older": ([_api_message("om_old", "text", {"text": "旧的"})], ""),
    }

    def fake_page(_client, _container, _cid, _limit, page_token=""):
        return pages[page_token]

    patch_media("_page_messages", fake_page)
    text, catalog, cursor, _shown = fetch_chat_history(object(), "oc_page", limit=10)
    assert "新的" in text
    assert "continue=true" in text
    assert cursor["chat_token"] == "older"
    text2, _catalog2, cursor2, _shown2 = fetch_chat_history(
        object(), "oc_page", limit=10, cursor=cursor, seq_base=len(catalog)
    )
    assert "旧的" in text2
    assert "已经到最旧" in text2
    assert cursor2 == {}


def test_merge_page_queues_extra_images(monkeypatch, tmp_path, patch_media):
    images = [[{"tag": "img", "image_key": f"img_v2_{index}"}] for index in range(6)]
    store = {"om_outer": [_api_message("om_leaf", "post", {"content": images}, sender="乙")]}

    def fake_get(_client, mid, _emit, *, strict=False):
        return [_to_quoted(item) for item in store.get(mid, [])]

    def fake_download(_client, *, message_id, file_key, resource_type, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")
        return dest.resolve()

    patch_media("merged_turns", fake_get)
    patch_media("_get_quote_messages", lambda client, mid, emit, **kwargs: fake_get(client, mid, emit))
    patch_media("download_resource", fake_download)
    patch_media("history_temp_dir", lambda _chat: tmp_path)
    catalog = {"h1": {"message_id": "om_outer", "kind": "merge", "key": "om_outer", "name": "合并转发"}}
    result = download_history_media(object(), "oc_imgs", catalog, ["h1"])
    assert "还有 1 个附件没下载" in result
    assert "h2" in catalog
    assert catalog["h2"]["key"] == "img_v2_5"
    assert "[图片 h2]" in result

def test_long_merge_text_is_split(tmp_path):
    from bridge.feishu.media.attachments import write_text_parts

    dest = tmp_path / "merge.md"
    body = "甲" * 25
    paths = write_text_parts(dest, body, cap=10)
    assert len(paths) == 3
    chunks = []
    for path in paths:
        body_text = path.read_text(encoding='utf-8')
        _header, chunk = body_text.split(chr(10) + chr(10), 1)
        chunks.append(chunk)
    assert ''.join(chunks) == body
