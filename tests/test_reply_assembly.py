# -*- coding: utf-8 -*-
from bridge.cursor.messages import _assistant_text, assemble_reply, select_formal_reply


def test_deltas_are_joined_as_is():
    assert assemble_reply([("assistant", "你"), ("assistant", "好。")]) == "你好。"


def test_delta_equal_to_the_opening_is_not_dropped():
    events = [("assistant", "我先看。"), ("assistant", "然后"), ("assistant", "我"), ("assistant", "改了。")]
    assert assemble_reply(events) == "我先看。然后我改了。"
    events = [("assistant", "|"), ("assistant", " 项目 |\n"), ("assistant", "|")]
    assert assemble_reply(events) == "| 项目 |\n|"


def test_tool_does_not_drop_earlier_text():
    events = [
        ("assistant", "先看口径。"),
        ("tool", ""),
        ("assistant", "文件已发回。"),
    ]
    assert assemble_reply(events) == "先看口径。\n\n文件已发回。"


def test_table_after_a_tool_starts_on_its_own_line():
    events = [
        ("assistant", "确认表格该怎么写。\n"),
        ("tool", ""),
        ("assistant", "| 名称 | 类型 |\n|---|---|\n| 默认分支 | 目录 |"),
    ]
    assert assemble_reply(events) == "确认表格该怎么写。\n\n| 名称 | 类型 |\n|---|---|\n| 默认分支 | 目录 |"


def test_thinking_does_not_drop_earlier_text():
    events = [
        ("assistant", "先看口径。"),
        ("thinking", "想一下"),
        ("assistant", "文件已发回。"),
    ]
    assert assemble_reply(events) == "先看口径。文件已发回。"


def test_empty_thinking_does_not_split():
    events = [
        ("assistant", "先看。"),
        ("thinking", "  "),
        ("assistant", "还在这段"),
    ]
    assert assemble_reply(events) == "先看。还在这段"


def test_repeated_sentences_are_left_to_the_model():
    events = [
        ("assistant", "要改的有两条。细节在后面。"),
        ("assistant", "要改的有两条。改成最后一稿。"),
    ]
    assert assemble_reply(events) == "要改的有两条。细节在后面。要改的有两条。改成最后一稿。"


def test_deltas_without_sentence_end_append():
    assert assemble_reply([("assistant", "你好"), ("assistant", "世界")]) == "你好世界"


def test_table_tokens_keep_spaces_and_newlines():
    events = [
        ("assistant", "测试表。"),
        ("assistant", "\n\n"),
        ("assistant", "|"),
        ("assistant", " "),
        ("assistant", "项目"),
        ("assistant", " "),
        ("assistant", "|"),
        ("assistant", " "),
        ("assistant", "内容"),
        ("assistant", " "),
        ("assistant", "|\n"),
        ("assistant", "| --- | --- |\n"),
        ("assistant", "| 类型 | 表格 |"),
    ]
    assert assemble_reply(events) == (
        "测试表。\n\n| 项目 | 内容 |\n| --- | --- |\n| 类型 | 表格 |"
    )


def test_repeated_newline_deltas_stay():
    assert assemble_reply([("assistant", "\n"), ("assistant", "\n")]) == "\n\n"


def test_ending_on_a_tool_keeps_the_text():
    assert assemble_reply([("assistant", "先看口径。"), ("tool", "")]) == "先看口径。"


def test_empty_segment_does_not_cover_the_text():
    events = [("assistant", "甲。"), ("tool", ""), ("tool", "")]
    assert assemble_reply(events) == "甲。"


class _Block:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class _Inner:
    def __init__(self, text: str) -> None:
        self.content = [_Block(text)]


class _Message:
    def __init__(self, text: str) -> None:
        self.message = _Inner(text)


def test_assistant_text_keeps_table_whitespace():
    raw = "| 项目 | 内容 |\n| --- | --- |\n"
    assert _assistant_text(_Message(raw)) == raw
    assert _assistant_text(_Message("\n")) == "\n"
    assert _assistant_text(_Message(" ")) == " "


def test_stream_without_sdk_result_keeps_streamed_text():
    text, wrote = select_formal_reply(streamed="已经写出。", sdk_result="")
    assert text == "已经写出。"
    assert wrote is True


def test_sdk_result_is_the_formal_reply_not_the_narration():
    table = "| 项目 | 内容 |\n| --- | --- |\n| 类型 | 表格 |"
    text, wrote = select_formal_reply(
        streamed="先读回复口径。我打开这一章。\n\n" + table,
        sdk_result=table,
    )
    assert text == table
    assert wrote is True


def test_empty_reply_is_not_written_output():
    text, wrote = select_formal_reply(streamed="", sdk_result="")
    assert text == ""
    assert wrote is False

    text, wrote = select_formal_reply(streamed="\n", sdk_result=" ")
    assert text == ""
    assert wrote is False
