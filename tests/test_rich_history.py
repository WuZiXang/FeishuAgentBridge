import json
from types import SimpleNamespace as NS

from bridge.feishu.media import attachments, history, quotes
from bridge.feishu.media.parse import Attachment, QuotedTurn


def _message(mid, kind="text", content=None, *, upper="", created="1"):
    return NS(message_id=mid, msg_type=kind, message_type=kind,
              body=NS(content=json.dumps(content or {}, ensure_ascii=False)),
              content=json.dumps(content or {}, ensure_ascii=False),
              upper_message_id=upper, create_time=created, deleted=False,
              sender=NS(id="ou_person", sender_type="user", sender_name="甲"),
              mentions=[], parent_id="", root_id="", thread_id="", quote=None)


def _event(message):
    return NS(event=NS(message=message, quote=None), _raw_event={})


def test_reference_extraction_only_follows_structural_fields(patch_media):
    message = _message("om_now", "post", {
        "title": "om_title",
        "content": [[{"tag": "text", "text": "om_text"}],
                    [{"tag": "code_block", "text": "om_code"}],
                    [{"tag": "quote", "message_id": "om_real", "text": "om_snapshot"}]],
        "metadata": {"message_id": "om_unrelated"},
    }, upper="om_container")
    turn, next_ids, _ = quotes._to_quoted(message)
    assert next_ids == ["om_real"]
    assert turn.upper_message_id == "om_container"
    assert quotes.quote_seed_ids(_event(message), "om_now") == ["om_real"]
    requested = []

    def fetch(_client, mid, _emit, **kwargs):
        requested.append(mid)
        return [(QuotedTurn(mid, "乙", "引用原文"), [], "")]

    patch_media("_get_quote_messages", fetch)
    turns, _cursor, links = quotes.fetch_quoted_context(object(), _event(message), include_history=False)
    assert requested == ["om_real"]
    assert [turn.message_id for turn in turns] == ["om_real"]
    assert links == {"om_real": []}


def test_ordinary_quote_does_not_deliver_all_folded_children(monkeypatch):
    root = _message("om_outer", "merge_forward")
    child = _message("om_leaf", content={"text": "不应自动送入的折叠内容"}, upper="om_outer")
    response = NS(success=lambda: True, data=NS(items=[root, child]))
    client = NS(im=NS(v1=NS(message=NS(get=lambda _request: response))))
    event = _event(_message("om_now"))
    event.event.message.parent_id = "om_outer"
    turns, _cursor, links = quotes.fetch_quoted_context(client, event, include_history=False)
    assert [turn.message_id for turn in turns] == ["om_outer"]
    assert links == {"om_outer": []}
    assert turns[0].attachments[0].kind == "merge"


def test_prepare_preserves_visible_post_code_and_empty_attachment():
    raw = "标题\n```text\n机器人标题\n\n请升级至最新版本客户端，以查看内容\n<at user_id=\"\"></at>\n```\n\n> 引用"
    turn = QuotedTurn("om_post", "甲", raw, message_type="post")
    empty = QuotedTurn("om_file", "乙", "", [Attachment("file", "key")], message_type="post")
    kept, dropped = quotes.prepare_quoted_turns([turn, empty], "机器人标题")
    assert not dropped
    assert kept[0].text == raw
    assert kept[1].text == ""
    assert attachments._quoted_body(kept[1]) == "[附件]"


def test_flat_merge_tree_uses_one_fetch_and_outer_resource_id(patch_media):
    raw = [
        _message("om_outer", "merge_forward"),
        _message("om_nested", "merge_forward", upper="om_outer", created="2"),
        _message("om_leaf", "image", {"image_key": "image_key"}, upper="om_nested", created="3"),
        _message("om_sibling", content={"text": "同级正文"}, upper="om_outer", created="4"),
    ]
    calls = []

    def fetch(_client, mid, _emit, *, strict=False):
        calls.append(mid)
        assert mid == "om_outer"
        return [quotes._to_quoted(item) for item in raw]

    patch_media("merged_turns", fetch)
    text, files, resume = attachments.expand_merge(object(), "om_outer")
    assert calls == ["om_outer"]
    assert text.count("同级正文") == 1
    assert text.count("[图片]") == 1
    assert len(files) == 1
    assert files[0].source_message_id == "om_leaf"
    assert files[0].resource_message_id == "om_outer"
    assert resume == {}


def test_flat_merge_cursor_survives_catalog_roundtrip(patch_media, monkeypatch, tmp_path):
    raw = [_message("om_outer", "merge_forward")]
    raw.extend(_message(f"om_leaf{i}", content={"text": f"正文{i}"}, upper="om_outer", created=str(i)) for i in range(5))
    calls = []

    def fetch(_client, mid, _emit, *, strict=False):
        calls.append(mid)
        assert mid == "om_outer", "merged child IDs must not be fetched directly after resuming"
        return [quotes._to_quoted(item) for item in raw]

    patch_media("merged_turns", fetch)
    monkeypatch.setattr(attachments, "MAX_MERGE_MESSAGES", 2)
    patch_media("history_temp_dir", lambda _chat: tmp_path)
    first, _files, resume = attachments.expand_merge(object(), "om_outer")
    catalog = {}
    history.queue_history_followups(catalog, resume, [], "generation")
    catalog = json.loads(json.dumps(catalog))
    original = list(catalog)
    second = history.download_history_media(object(), "oc_test", catalog, original, namespace="generation")
    new_refs = [ref for ref in catalog if ref not in original]
    third = history.download_history_media(object(), "oc_test", catalog, new_refs, namespace="generation")
    assert "正文0" in first and "正文1" in first
    assert "正文2" in second and "正文3" in second
    assert "正文4" in third
    assert "正文0" not in second and "正文2" not in third
    assert calls == ["om_outer"] * 3
    assert all(spec["message_id"] == "om_outer" for spec in catalog.values())


def test_both_history_download_paths_keep_resource_root(patch_media, tmp_path):
    raw = [_message("om_outer", "merge_forward"),
           _message("om_leaf", "image", {"image_key": "image_key"}, upper="om_outer")]

    def fetch(_client, mid, _emit, *, strict=False):
        return [quotes._to_quoted(item) for item in raw]

    calls = []

    def download(_client, *, message_id, file_key, resource_type, dest):
        calls.append((message_id, file_key))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"image")
        return dest

    patch_media("merged_turns", fetch)
    patch_media("download_resource", download)
    patch_media("history_temp_dir", lambda _chat: tmp_path)
    catalog = {"h1": {"kind": "merge", "message_id": "om_outer", "key": "om_outer"}}
    history.download_history_media(object(), "oc_test", catalog, ["h1"])
    assert calls == [("om_outer", "image_key")]
    calls.clear()
    history.download_history_media(object(), "oc_test", catalog, ["h1"], namespace="generation")
    assert not calls
    ref = next(ref for ref in catalog if ref != "h1")
    restored = json.loads(json.dumps(catalog))
    assert restored[ref]["message_id"] == "om_leaf"
    assert restored[ref]["resource_message_id"] == "om_outer"
    history.download_history_media(object(), "oc_test", restored, [ref], namespace="generation")
    assert calls == [("om_outer", "image_key")]


def test_folder_is_lazy_and_only_expands_requested_level(monkeypatch, patch_media, tmp_path):
    from bridge.feishu.media import cloud

    gets = []

    def get_json(_client, uri):
        gets.append(uri)
        return {"items": [{"file_key": "child", "name": "报告.xlsx", "is_folder": False},
                          {"file_key": "subfolder", "name": "子目录", "is_folder": True}], "all_count": 2}

    monkeypatch.setattr(cloud, "_get_json", get_json)
    patch_media("history_temp_dir", lambda _chat: tmp_path)
    calls = []
    patch_media("download_resource", lambda *args, **kwargs: calls.append(kwargs))
    catalog = {}
    ref = history.register_source(catalog, "generation", "om_child", "folder", "folder/key", "资料", resource_message_id="om_outer")
    assert gets == []
    text = history.download_history_media(object(), "oc_test", catalog, [ref], namespace="generation")
    assert "报告.xlsx" in text and "子目录" in text
    assert calls == []
    assert len(gets) == 1
    assert "/files/folder%2Fkey/folder?" in gets[0]
    assert "srcid=om_outer" in gets[0] and "recursive=false" in gets[0]
    children = [spec for key, spec in catalog.items() if key != ref]
    assert {spec["kind"] for spec in children} == {"file", "folder"}
    assert all(spec["message_id"] == "om_child" and spec["resource_message_id"] == "om_outer" for spec in children)


def test_history_excerpt_understands_long_and_quoted_fences():
    text = "说明\n````lua\nprint('```')\n秘密正文\n````\n> ~~~lua\n> code\n> 更多代码\n> ~~~\n结尾"
    preview, has_code = history.history_excerpt(text, 60)
    assert has_code
    assert "print('```')" in preview and "code" in preview
    assert "秘密正文" not in preview and "更多代码" not in preview
    assert len(preview) <= 60


def test_history_mentions_exclude_code_and_quote_snapshots(tmp_path):
    from bridge.feishu import mentions

    message = _message("om_post", "post", {"content": [
        [{"tag": "code_block", "text": "@_user_1"}],
        [{"tag": "quote", "content": [[{"tag": "at", "user_id": "ou_snapshot", "user_name": "引用里的人"}]]}],
        [{"tag": "at", "user_id": "ou_visible", "user_name": "正文里的人"}],
    ]})
    message.mentions = [NS(key="@_user_1", id="ou_code", name="代码里的人"),
                        NS(key="@_user_2", id="ou_snapshot", name="引用里的人"),
                        NS(key="@_user_3", id="ou_visible", name="正文里的人")]
    mentions.set_library_path(tmp_path / "names.json")
    try:
        turn, _links, _thread = quotes._to_quoted(message)
        record = history._history_record(message)
    finally:
        mentions.set_library_path(None)
    assert "@_user_1" in turn.text
    assert "代码里的人" not in turn.mention_names
    assert "引用里的人" not in turn.mention_names
    assert record["mention_ids"] == ["ou_visible"]
    assert "正文里的人" in record["mention_names"]


def test_folder_client_pagination_keeps_original_resource_context(monkeypatch, patch_media, tmp_path):
    from bridge.feishu.media import cloud

    monkeypatch.setattr(cloud, "_get_json", lambda *_: {
        "items": [{"file_key": f"key{i}", "name": f"file{i}.txt", "is_folder": False} for i in range(3)],
        "all_count": 7,
    })
    monkeypatch.setattr(history, "MAX_HISTORY_FOLDER_ITEMS", 2)
    patch_media("history_temp_dir", lambda _chat: tmp_path)
    catalog = {}
    ref = history.register_source(catalog, "generation", "om_leaf", "folder", "folder_key", "目录", resource_message_id="om_outer")
    result = history.download_history_media(object(), "oc_test", catalog, [ref], namespace="generation")
    assert "file0.txt" in result and "file1.txt" in result and "file2.txt" not in result
    assert "还有 4 个没有返回" in result
    page_ref = next(key for key, spec in catalog.items() if spec["kind"] == "folder" and spec.get("resume"))
    restored = json.loads(json.dumps(catalog))
    again = history.download_history_media(object(), "oc_test", restored, [page_ref], namespace="generation")
    assert "file2.txt" in again and "file0.txt" not in again
    assert restored[page_ref]["resource_message_id"] == "om_outer"


def test_standalone_folder_is_addressable_as_a_forwarded_leaf():
    from bridge.feishu.media.parse import parse_message
    from bridge.feishu.rules import SUPPORTED_TYPES

    message = _message("om_directory", "folder", {"file_key": "folder_key", "file_name": "材料"})
    assert "folder" in SUPPORTED_TYPES
    folder, = parse_message(_event(message)).attachments
    assert (folder.kind, folder.name, folder.source_message_id) == ("folder", "材料", "om_directory")
    _, refs = history.render_history_page([history._history_record(message)], namespace="chat/2")
    assert next(iter(refs.values())) == {"kind":"folder", "key":"folder_key", "name":"材料", "message_id":"om_directory"}


def test_long_lazy_index_is_readable_without_filling_model_context(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "history_temp_dir", lambda _: tmp_path)
    nested = [Attachment(kind="file", key=f"k{i}", name=f"book{i}.xlsx", source_message_id="om_leaf") for i in range(200)]
    monkeypatch.setattr(history, "read_history_message", lambda *_a, **_k: ("正文", nested, {}))
    catalog = {"h1": {"kind":"merge", "key":"om_root", "message_id":"om_root"}}
    answer = history.download_history_media(object(), chat_id="chat", catalog=catalog, ids=["h1"], namespace="chat/2")
    index, = tmp_path.rglob("index_*.txt")
    assert str(index) in answer and len(answer) < 3000
    assert "book199.xlsx" in index.read_text(encoding="utf-8") and len(catalog) == 201


def test_empty_nested_flat_merge_stays_in_the_outer_response(patch_media):
    raw = [_message("om_root", "merge_forward"), _message("om_empty", "merge_forward", upper="om_root"),
           _message("om_direct", "text", {"text": "直属消息"})]
    def get(_client, mid, _emit, *, strict=False):
        assert mid == "om_root"
        return [quotes._to_quoted(m) for m in raw]
    patch_media("merged_turns", get)
    text, files, resume = attachments.expand_merge(object(), "om_root")
    assert "没有可见" in text and "直属消息" in text and not files and not resume


def test_legacy_merge_cursor_reads_hostless_page_without_guessing_resource_owner(patch_media):
    leaf = _message("om_leaf", "post", {"files": [{"file_key": "book", "file_name": "附件.xlsx"}]})
    def get(_client, mid, _emit, *, strict=False):
        assert mid == "om_inner"
        return [quotes._to_quoted(leaf)]
    patch_media("merged_turns", get)
    text, files, resume = attachments.expand_merge(object(), "om_inner",
        resume={"queue": ["om_inner"], "seen": ["om_outer"]})
    assert "附件.xlsx" in text and len(files) == 1 and not resume
    assert files[0].source_message_id == "om_leaf" and not files[0].resource_message_id
