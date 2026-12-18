import json
from types import SimpleNamespace as NS

import pytest

from bridge.feishu.media.parse import _parse_content, _parse_typed_content, parse_message


def post(body, *, mentions=None):
    return _parse_typed_content("post", body, "om_current", strict=True, mentions=mentions)


def row(*elements):
    return [list(elements)]


def text(value, **kwargs):
    return {"tag": "text", "text": value, **kwargs}


def md(value):
    return {"tag": "md", "text": value}


@pytest.mark.parametrize("wrap", [lambda x: x, lambda x: {"zh_cn": x},
                                      lambda x: {"post": {"zh_cn": x}},
                                      lambda x: {"post": x}, lambda x: {"ja_jp": x}])
def test_post_shapes_keep_title_and_blank_paragraphs(wrap):
    parsed = post(wrap({"title": "标题", "content": [[text("首段")], [], [text("尾段")]]}))
    assert parsed.text == "标题\n首段\n\n尾段"
    assert parsed.control_text == ""


def test_modern_body_wins_without_repeating_legacy_text_but_keeps_resources():
    parsed = post({"content_v2": row(md("**新正文**")),
                   "content": row(text("旧正文"), {"tag": "img", "image_key": "img_old"},
                                  {"tag": "file", "file_key": "book", "file_name": "book.xlsx"})})
    assert "**新正文**" in parsed.text
    assert "旧正文" not in parsed.text
    assert "[图片]" in parsed.text and "book.xlsx" in parsed.text
    assert [(a.kind, a.key) for a in parsed.attachments] == [("image", "img_old"), ("file", "book")]


def test_resource_only_modern_keeps_legacy_body_once():
    parsed = post({"content_v2": row({"tag": "img", "image_key": "img_new"}),
                   "content": row(text("说明"))})
    assert parsed.text == "说明\n[图片]"
    assert [(a.kind, a.key) for a in parsed.attachments] == [("image", "img_new")]
    assert parsed.control_text == ""


def test_resource_only_modern_and_legacy_share_one_resource_label():
    parsed = post({"content_v2": row({"tag": "img", "image_key": "img_same"}),
                   "content": row(text("说明"), {"tag": "img", "image_key": "img_same"})})
    assert parsed.text == "说明[图片]"
    assert len(parsed.attachments) == 1


def test_legacy_complement_does_not_add_stale_mentions_or_cloud_links():
    parsed = post({"content_v2": row(text("新正文")),
                   "content": row({"tag": "at", "user_id": "ou_stale"},
                                  text("https://a.feishu.cn/docx/stale"),
                                  {"tag": "file", "file_key": "folder", "file_name": "目录", "is_folder": True})})
    assert parsed.mention_ids == []
    assert [(a.kind, a.key) for a in parsed.attachments] == [("folder", "folder")]
    assert parsed.text == "新正文\n[文件夹：目录]"


def test_native_link_keeps_label_and_destination():
    parsed = post({"content": row(text("读"), {"tag": "a", "text": "数据表", "href": "https://a.feishu.cn/sheets/real"})})
    assert parsed.text == "读[数据表](https://a.feishu.cn/sheets/real)"
    assert [(a.kind, a.token) for a in parsed.attachments] == [("sheet", "real")]


def test_inline_resource_labels_follow_text_order_and_names_update():
    parsed = post({"content": row(text("前"), {"tag": "file", "file_key": "book"}, text("后"),
                                  {"tag": "img", "image_key": "img_one"}),
                   "files": [{"file_key": "book", "file_name": "book.xlsx"}]})
    assert parsed.text == "前[文件：book.xlsx]后[图片]"
    assert len(parsed.attachments) == 2


def test_file_media_image_duplicates_and_folder_records():
    parsed = post({"content": row({"tag": "file", "file_key": "clip"},
                                  {"tag": "media", "file_key": "clip", "file_name": "clip.mp4", "image_key": "img_cover"},
                                  {"tag": "img", "image_key": "img_cover"}),
                   "files": [{"file_key": "folder", "file_name": "目录", "is_folder": "true"}]})
    assert [(a.kind, a.key, a.name) for a in parsed.attachments] == [
        ("media", "clip", "clip.mp4"), ("image", "img_cover", "img_cover.jpg"), ("folder", "folder", "目录")]
    assert "[文件夹：目录]" in parsed.text
    assert "[视频：clip.mp4]" in parsed.text


def test_native_styles_preserve_control_text_and_plain_spaces():
    parsed = post({"content": row(text(" /stop ", style=["bold", "italic", "underline", "lineThrough"]))})
    assert "**" in parsed.text and "<u>" in parsed.text and "~~" in parsed.text
    assert parsed.control_text == " /stop "


def test_control_text_requires_structurally_plain_body():
    assert post({"content": row(text("/stop"))}).control_text == "/stop"
    assert post({"content": row(text("@foo /stop"))}).control_text == "@foo /stop"
    for element in (md("/stop"), {"tag": "code", "text": "/stop"},
                    {"tag": "code_block", "text": "/stop"}, {"tag": "note", "text": "/stop"},
                    {"tag": "a", "text": "/stop", "href": "https://example.com"},
                    {"tag": "quote", "text": "/stop"}):
        assert post({"content": row(element)}).control_text == ""
    assert _parse_typed_content("text", {"text": "/stop"}, "om_t", strict=True).control_text is None


def test_native_mentions_resolve_names_self_all_and_sdk_keys():
    from bridge.feishu import mentions

    mentions._KNOWN_BOTS.add("ou_self_post")
    entries = [NS(key="@_user_1", name="甲", id=NS(open_id="ou_person")),
               NS(key="@_user_2", name="桥", id=NS(open_id="ou_self_post"))]
    try:
        parsed = post({"content": row({"tag": "at", "user_id": "ou_person"}, text(" "),
                                      {"tag": "at", "user_id": "all"}, text(" "),
                                      {"tag": "at", "user_id": "ou_self_post"})}, mentions=entries)
        assert parsed.text == "@甲 @所有人 @你"
        assert parsed.mention_ids == ["ou_person", "all", "ou_self_post"]
        assert "ou_" not in parsed.text
        assert post({"content": row({"tag": "at", "user_id": "ou_self_post"}, text(" /stop"))}).control_text == " /stop"
        placeholder = post({"content": row(text("@_user_2 /stop @_user_1"))}, mentions=entries)
        assert placeholder.text == "@你 /stop @甲"
        assert placeholder.control_text == " /stop @甲"
    finally:
        mentions._KNOWN_BOTS.discard("ou_self_post")


def test_parse_message_passes_sdk_mentions_to_post_renderer():
    event = NS(event=NS(message=NS(message_type="post", message_id="om_msg",
                                  content=json.dumps({"content": row({"tag": "at", "user_id": "ou_x"})}),
                                  mentions=[NS(key="@_user_1", name="小明", id=NS(open_id="ou_x"))])))
    assert parse_message(event).text == "@小明"


def test_markdown_links_reference_images_mentions_and_code_boundaries():
    body = (
        "[表][doc]\n\n[doc]: https://a.feishu.cn/sheets/target\n\n"
        "![截图](img_v3_picture) <at user_id=\"ou_person\">甲</at> <at user_id='all'></at>\n\n"
        "`![伪图](img_v3_inline) <at user_id=\"ou_fake\">假</at> https://a.feishu.cn/docx/code`\n\n"
        "~~~python\n![伪图](img_v3_fenced)\nhttps://a.feishu.cn/docx/fenced\n~~~"
    )
    parsed = post({"content": row(md(body))})
    assert [(a.kind, a.key or a.token) for a in parsed.attachments] == [("image", "img_v3_picture"), ("sheet", "target")]
    assert parsed.mention_ids == ["ou_person", "all"]
    assert "[图片：截图]" in parsed.text
    assert "[表][doc]\n\n[doc]: https://a.feishu.cn/sheets/target" in parsed.text
    assert "<at user_id=\"ou_fake\">" in parsed.text
    assert "~~~python" in parsed.text


@pytest.mark.parametrize("source", [
    "> ```\n> ![伪图](img_v3_fake)\n> https://a.feishu.cn/docx/fake\n> ```",
    "- ```python\n  ![伪图](img_v3_fake)\n  https://a.feishu.cn/docx/fake\n  ```",
    "```\n![伪图](img_v3_fake)\nhttps://a.feishu.cn/docx/fake",
    "`` ![伪图](img_v3_fake) https://a.feishu.cn/docx/fake ` ``",
])
def test_nested_unclosed_and_variable_code_do_not_create_resources(source):
    parsed = post({"content": row(md(source))})
    assert parsed.attachments == []
    assert "img_v3_fake" in parsed.text and "https://a.feishu.cn/docx/fake" in parsed.text


def test_escaped_markdown_images_are_text_and_remote_images_are_not_native_downloads():
    parsed = post({"content": row(md(r"\![literal](img_v3_literal) ![remote](https://example.com/p.png)"))})
    assert parsed.attachments == []
    assert "literal" in parsed.text and "https://example.com/p.png" in parsed.text


def test_markdown_nested_blocks_tables_styles_and_blank_lines():
    source = "# 标题\n\n1. **甲**\n   - 乙\n\n> 引用\n\n\n尾段\n\n| 列 | 值 |\n|:---|---:|\n| a | ~~b~~ |"
    parsed = post({"content": row(md(source))})
    assert parsed.text == source


def test_native_nested_blocks_keep_readable_children_and_order():
    parsed = post({"content": [
        {"tag": "paragraph", "children": [text("首"), {"tag": "a", "text": "链接", "href": "https://example.com"}]},
        {"tag": "ol", "children": [{"tag": "li", "children": [text("甲")]}, {"tag": "li", "children": [text("乙")]}]},
    ]})
    assert parsed.text == "首[链接](https://example.com)\n1. 甲\n2. 乙"
    assert parsed.control_text == ""


def test_quote_snapshot_mentions_do_not_route_the_current_message():
    parsed = post({"content": row({"tag": "quote", "content": row({"tag": "at", "user_id": "all"})})})
    assert "@所有人" in parsed.text
    assert parsed.mention_ids == []


def test_native_code_keeps_trailing_blank_lines_and_fullwidth_slashes():
    code = "／stop\n\n\n"
    parsed = post({"content": row({"tag": "code_block", "language": "text", "text": code})})
    assert parsed.text == "```text\n" + code + "```"
    assert parsed.control_text == ""


def test_marker_like_input_is_preserved():
    literal = "\uf000post:0\uf001"
    parsed = post({"content": row(text(literal), {"tag": "img", "image_key": "img_one"})})
    assert parsed.text == literal + "[图片]"
    parsed = post({"content": row(md("&#61440;post:0&#61441;"), {"tag": "img", "image_key": "img_one"})})
    assert parsed.text == "&#61440;post:0&#61441;[图片]"


@pytest.mark.parametrize("suffix", ["0", "999"])
def test_escaped_markdown_marker_lookalikes_cannot_duplicate_resources_or_crash(suffix):
    source = "&#61440;post\\:" + suffix + "&#61441;"
    parsed = post({"content": row(md(source), {"tag": "img", "image_key": "img_one"})})
    assert parsed.text == source + "[图片]"
    assert len(parsed.attachments) == 1


def test_markdown_quotes_do_not_route_or_download_images_from_current_message():
    parsed = post({"content": row(md('> <at user_id="ou_self">桥</at> ![quoted](img_quoted)\n\n正文'))})
    assert parsed.text == "> @桥 [图片：quoted]\n\n正文"
    assert parsed.mention_ids == []
    assert parsed.attachments == []


def test_markdown_nested_quote_is_isolated_but_current_nodes_still_work():
    source = '- > <at user_id="all"></at> ![quoted](img_quoted)\n\n<at user_id="ou_current">甲</at> ![current](img_current)'
    parsed = post({"content": row(md(source))})
    assert parsed.mention_ids == ["ou_current"]
    assert [(a.kind, a.key, a.source_message_id) for a in parsed.attachments] == [("image", "img_current", "om_current")]
    assert parsed.text == "- > @所有人 [图片：quoted]\n\n@甲 [图片：current]"


@pytest.mark.parametrize("source", [
    '\n\n[链接](https://example.com "标题")\n\n[引用][ref]\n\n[ref]: https://example.com/other "标题二"\n\n',
    '  + 第一\n\n    + 二级\\*字面量\\*\n\n  + 末尾\n',
    '| 甲 | 乙 |\n| :---- | ----: |\n| a | `code` |\n\n',
    '~~~~python extra-info\n# \\*原样\\*\n\n\n~~~~\n\n    缩进代码\n',
    '前文  \r\n后文\r\n\r\n~~~text\r\na\r\n~~~\r\n',
])
def test_authored_markdown_without_feishu_replacements_is_preserved_exactly(source):
    assert post({"content": row(md(source))}).text == source


def test_feishu_replacements_preserve_surrounding_authored_markdown():
    source = ('[链接](https://example.com "标题")\n\n'
              '| 甲 | 乙 |\n| :--- | ---: |\n| ![图](img_one "图片标题") | **<at user_id="ou_person">甲</at>** |\n\n'
              '~~~text\n![伪图](img_code)\n~~~\n\n[ref]: https://example.com "参考标题"\n')
    expected = source.replace('![图](img_one "图片标题")', '[图片：图]').replace('<at user_id="ou_person">甲</at>', '@甲')
    parsed = post({"content": row(md(source))})
    assert parsed.text == expected
    assert [(a.kind, a.key) for a in parsed.attachments] == [("image", "img_one")]


def test_long_ownerless_quote_gets_lazy_current_detail_and_balanced_excerpt():
    snapshot = "~~~python\n" + "x = 1\n" * 120 + "~~~\n\n末尾"
    body = {"content": row({"tag": "quote", "text": snapshot}, {"tag": "quote", "text": snapshot})}
    parsed = _parse_typed_content("post", body, "om_current", strict=True, compact_quotes=True)
    assert [(a.kind, a.key, a.source_message_id) for a in parsed.attachments] == [("detail", "om_current", "om_current")]
    assert "~~~" not in parsed.text
    assert "完整原文见引用消息" in parsed.text
    full = _parse_typed_content("post", body, "om_current", strict=False, compact_quotes=False)
    assert "x = 1\n> x = 1" in full.text and "> ~~~" in full.text


@pytest.mark.parametrize("content", [None, 1, True, "bad", {}, [None, 5, "oops"], [[None, text("/stop")]]])
def test_malformed_content_does_not_raise_or_authorize_controls(content):
    parsed = post({"content": content})
    assert isinstance(parsed.text, str)
    assert parsed.control_text == ""


@pytest.mark.parametrize("raw", [None, 2, [], "{broken", "[]"])
def test_malformed_json_shape_is_ignored(raw):
    assert _parse_content(raw) == {}


def test_nonchosen_locales_do_not_create_phantom_resources():
    parsed = post({"zh_cn": {"content": row(text("中文"))},
                   "en_us": {"content": row({"tag": "img", "image_key": "img_other_locale"})}})
    assert parsed.text == "中文"
    assert parsed.attachments == []


def test_empty_preferred_locale_falls_back_to_populated_locale():
    parsed = post({"zh_cn": {"title": "", "content": [[]]},
                   "en_us": {"content": row(text("Available"))}})
    assert parsed.text == "Available"


@pytest.mark.parametrize("body", ['<at user_id="all"/>', '<at user_id="all">\n所有人\n</at>'])
def test_standalone_markdown_at_block(body):
    parsed = post({"content": row(md(body))})
    assert parsed.mention_ids == ["all"] and parsed.text.strip() == "@所有人"
    assert not post({"content": row(md("> " + body.splitlines()[0]))}).mention_ids


@pytest.mark.parametrize("legacy", [[], row(text("旧版正文"))])
def test_linked_image_survives_modern_resource_only_fallback(legacy):
    url = "https://example.com/model.png"
    parsed = post({"content_v2": row(md(f"![示例]({url})")), "content": legacy})
    assert url in parsed.text and not parsed.attachments
    if legacy:
        assert "旧版正文" in parsed.text
