import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from bridge.feishu.media import attachments as media
from bridge.feishu.media.parse import Attachment, ParsedMessage, _parse_typed_content


def _image_bytes(format="PNG"):
    output = io.BytesIO()
    Image.new("RGB", (3, 2), (11, 22, 33)).save(output, format=format)
    return output.getvalue()


def _install_download(monkeypatch, tmp_path, payloads):
    calls = []
    monkeypatch.setattr(media, "inbox_dir", lambda _chat: tmp_path)

    def download(_client, *, message_id, file_key, resource_type, dest):
        calls.append((message_id, file_key, resource_type))
        value = payloads[file_key]
        if isinstance(value, Exception):
            raise value
        dest.write_bytes(value)
        return dest.resolve()

    monkeypatch.setattr(media, "download_resource", download)
    return calls


def _materialize(parsed):
    return media.materialize_attachments(object(), chat_id="oc_delivery", message_id="om_now", parsed=parsed)


def test_post_file_image_gets_native_visual_and_keeps_original(monkeypatch, tmp_path):
    payload = _image_bytes()
    calls = _install_download(monkeypatch, tmp_path, {"picture": payload, "book": b"workbook"})
    parsed = _parse_typed_content("post", {"content": [[{"tag": "text", "text": "看看截图和表格"}]], "files": [
        {"file_key": "picture", "file_name": "uploaded.dat"},
        {"file_key": "book", "file_name": "book.xlsx"},
    ]}, "om_now", strict=True)
    _materialize(parsed)
    picture, book = parsed.attachments
    assert calls == [("om_now", "picture", "file"), ("om_now", "book", "file")]
    assert Path(picture.local_path).suffix == ".dat"
    assert Path(picture.local_path).read_bytes() == payload
    assert Path(picture.visual_path).suffix == ".png"
    assert Path(picture.visual_path).read_bytes() == payload
    assert parsed.images == [picture]
    assert parsed.files == [picture, book]
    from cursor_sdk import SDKImage
    assert SDKImage.from_file(Path(picture.visual_path)).mime_type == "image/png"
    prompt = media.build_prompt(parsed, parsed.text)
    assert "图片已作为视觉输入附上" in prompt
    assert picture.visual_path in prompt and picture.local_path in prompt and book.local_path in prompt


@pytest.mark.parametrize(("format", "name", "suffix"), [("PNG", "wrong.jpg", ".png"), ("JPEG", "wrong.png", ".jpg"), ("BMP", "scan.bmp", ".png")])
def test_image_key_payload_uses_correct_visual_format(monkeypatch, tmp_path, format, name, suffix):
    payload = _image_bytes(format)
    _install_download(monkeypatch, tmp_path, {"picture": payload})
    item = Attachment(kind="image", key="picture", name=name, source_message_id="om_now")
    parsed = _materialize(ParsedMessage(text="", attachments=[item]))
    assert parsed.images == [item]
    assert Path(item.local_path).read_bytes() == payload
    assert Path(item.visual_path).suffix == suffix
    with Image.open(item.visual_path) as image:
        image.load()
        assert image.size == (3, 2)


def test_native_image_cap_includes_file_uploads_and_keeps_all_file_originals(monkeypatch, tmp_path):
    _install_download(monkeypatch, tmp_path, {str(n): _image_bytes() for n in range(media.MAX_FILES + 1)})
    parsed = ParsedMessage(text="", attachments=[Attachment(kind="file", key=str(n), name=f"{n}.png") for n in range(media.MAX_FILES + 1)])
    _materialize(parsed)
    assert len(parsed.images) == media.MAX_IMAGES
    assert len(parsed.files) == media.MAX_FILES
    for item in parsed.attachments[media.MAX_IMAGES:media.MAX_FILES]:
        assert item.local_path and not item.visual_path and not item.error
        assert "视觉输入超过" in item.note
    assert "文件超过" in parsed.attachments[-1].error
    assert not parsed.attachments[-1].retryable
    assert not parsed.attachments[-1].local_path


def test_mixed_images_share_visual_cap(monkeypatch, tmp_path):
    payloads = {str(n): _image_bytes() for n in range(media.MAX_IMAGES + 1)}
    calls = _install_download(monkeypatch, tmp_path, payloads)
    parsed = ParsedMessage(text="", attachments=[
        Attachment(kind="file" if n % 2 else "image", key=str(n), name=f"{n}.png")
        for n in range(media.MAX_IMAGES + 1)
    ])
    _materialize(parsed)
    assert len(parsed.images) == media.MAX_IMAGES
    assert len(calls) == media.MAX_IMAGES
    assert "图片超过" in parsed.attachments[-1].error


def test_historical_and_deferred_images_never_become_native(monkeypatch, tmp_path):
    calls = _install_download(monkeypatch, tmp_path, {"old": _image_bytes(), "old-file": _image_bytes()})
    parsed = ParsedMessage(text="", attachments=[
        Attachment(kind="image", key="old", name="old.png", source_message_id="om_old"),
        Attachment(kind="file", key="old-file", name="old-file.png", source_message_id="om_old"),
        Attachment(kind="image", key="deferred", name="lazy.png", deferred_ref="h1", local_path="stale.png", visual_path="stale.png"),
    ])
    _materialize(parsed)
    assert len(calls) == 2
    assert not parsed.images
    prompt = media.build_prompt(parsed, "")
    assert "作为视觉输入" not in prompt and "stale.png" not in prompt
    assert "h1，需要时用 download_history_media 打开" in prompt
    assert parsed.attachments[0].local_path in prompt


def test_resource_transport_uses_container_without_changing_visual_provenance(monkeypatch, tmp_path):
    calls = _install_download(monkeypatch, tmp_path, {"current": _image_bytes(), "historical": _image_bytes()})
    current = Attachment(kind="file", key="current", name="current.png", source_message_id="om_now", resource_message_id="om_container")
    historical = Attachment(kind="file", key="historical", name="old.png", source_message_id="om_leaf", resource_message_id="om_container")
    parsed = _materialize(ParsedMessage(text="", attachments=[current, historical]))
    assert calls == [("om_container", "current", "file"), ("om_container", "historical", "file")]
    assert parsed.images == [current] and historical.source_message_id == "om_leaf"


@pytest.mark.parametrize("kind", ["image", "file"])
def test_corrupt_image_is_reported_without_native_input(monkeypatch, tmp_path, kind):
    _install_download(monkeypatch, tmp_path, {"broken": b"\x89PNG\r\n\x1a\ninvalid"})
    parsed = _materialize(ParsedMessage(text="", attachments=[Attachment(kind=kind, key="broken", name="broken.png")]))
    item, = parsed.attachments
    assert item.error and not item.retryable and not parsed.images
    assert Path(item.local_path).read_bytes().endswith(b"invalid")
    prompt = media.build_prompt(parsed, "")
    assert "处理失败" in prompt and "作为视觉输入" not in prompt
    assert "原件已保留" in prompt


def test_empty_cloud_and_long_prompts_stay_truthful(monkeypatch, tmp_path):
    empty = media.build_prompt(ParsedMessage(text=""), "")
    assert "没有可读取" in empty and "分析这些图片" not in empty
    parsed = ParsedMessage(text="", attachments=[Attachment(kind="sheet", url="https://sample.feishu.cn/sheets/book")])
    monkeypatch.setattr(media, "inbox_dir", lambda _chat: tmp_path)
    _materialize(parsed)
    assert not list(tmp_path.iterdir())
    body = "正文" * 100000 + "最终尾部"
    prompt = media.build_prompt(parsed, body)
    assert body in prompt and "read_feishu_document" in prompt
    assert "已下载" not in prompt


def _fake_client(stream, *, code=0, status=200, name=""):
    response = SimpleNamespace(success=lambda: code == 0, file=stream, code=code, msg="failed", file_name=name,
                               raw=SimpleNamespace(status_code=status))
    return SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message_resource=SimpleNamespace(get=lambda _req: response))))


def test_download_reads_bounded_chunks_and_publishes_only_complete_file(monkeypatch, tmp_path):
    class BoundedStream(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= media.DOWNLOAD_CHUNK_BYTES
            return super().read(size)

    stream = BoundedStream(b"abcdef")
    dest = tmp_path / "resource.bin"
    result = media.download_resource(_fake_client(stream, name="book.xlsx"), message_id="om_now", file_key="key", resource_type="file", dest=dest)
    assert result.suffix == ".xlsx" and result.read_bytes() == b"abcdef"
    assert stream.closed and not list(tmp_path.glob("*.part")) and not dest.exists()


@pytest.mark.parametrize("failure", ["size", "empty", "interrupted"])
def test_download_failure_cleans_partial_and_keeps_existing_dest(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(media, "MAX_FILE_BYTES", 5)
    class Interrupted(io.BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise TimeoutError("interrupted")
            return super().read(2)
    stream = Interrupted(b"abcdef") if failure == "interrupted" else io.BytesIO(b"abcdef" if failure == "size" else b"")
    dest = tmp_path / "original.dat"
    dest.write_bytes(b"original")
    with pytest.raises(media.ResourceDownloadError) as error:
        media.download_resource(_fake_client(stream), message_id="om_now", file_key="key", resource_type="file", dest=dest)
    assert error.value.retryable == (failure == "interrupted")
    assert dest.read_bytes() == b"original" and stream.closed
    assert list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize(("code", "status", "retryable"), [(99991400, 400, True), (1, 503, True), (234003, 403, False), (234001, 400, False)])
def test_resource_failures_only_retry_transient_errors(code, status, retryable, tmp_path):
    with pytest.raises(media.ResourceDownloadError) as error:
        media.download_resource(_fake_client(None, code=code, status=status), message_id="om_now", file_key="key", resource_type="image", dest=tmp_path / "image.png")
    assert error.value.retryable is retryable and not list(tmp_path.iterdir())


def test_transient_pending_note_is_distinct_from_deferred_reference(monkeypatch, tmp_path):
    _install_download(monkeypatch, tmp_path, {"retry": media.ResourceDownloadError("网络超时", retryable=True)})
    parsed = _materialize(ParsedMessage(text="", attachments=[
        Attachment(kind="file", key="retry", name="retry.xlsx"),
        Attachment(kind="file", key="later", name="later.xlsx", deferred_ref="h-later"),
    ]))
    assert parsed.attachments[0].retryable and not parsed.attachments[1].retryable
    prompt = media.build_prompt(parsed, "")
    assert "下一条消息时会再尝试一次" in prompt and "h-later，需要时" in prompt
    assert "已下载" not in prompt


def test_successful_retry_clears_failure_and_pending_note(monkeypatch, tmp_path):
    payloads = {"retry": media.ResourceDownloadError("网络超时", retryable=True)}
    _install_download(monkeypatch, tmp_path, payloads)
    parsed = _materialize(ParsedMessage(text="", attachments=[Attachment(kind="file", key="retry", name="retry.txt")]))
    assert parsed.attachments[0].retryable
    payloads["retry"] = b"complete"
    _materialize(parsed)
    item, = parsed.attachments
    assert item.local_path and not item.error and not item.retryable and not item.note


def test_real_sdk_download_streams_and_closes_on_size_limit(monkeypatch, tmp_path):
    import requests
    import lark_oapi.core.token
    from lark_oapi.api.im.v1.resource.message_resource import MessageResource
    monkeypatch.setattr(media, "MAX_FILE_BYTES", 5)
    monkeypatch.setattr(lark_oapi.core.token, "verify", lambda *_: None)
    state = {"closed": False, "chunks": 0}

    class Response:
        status_code = 200
        headers = {}
        def __enter__(self):
            return self
        def __exit__(self, *_):
            state["closed"] = True
        def iter_content(self, size):
            assert size == media.DOWNLOAD_CHUNK_BYTES
            for _ in range(100):
                state["chunks"] += 1
                yield b"abcd"

    def request(*_args, **kwargs):
        assert kwargs["stream"] is True
        return Response()

    monkeypatch.setattr(requests, "request", request)
    resource = MessageResource(SimpleNamespace(domain="https://open.feishu.cn", timeout=10))
    client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message_resource=resource)))
    with pytest.raises(media.ResourceDownloadError, match="附件过大"):
        media.download_resource(client, message_id="om_now", file_key="key", resource_type="file", dest=tmp_path / "file.dat")
    assert state == {"closed": True, "chunks": 2} and not list(tmp_path.iterdir())


@pytest.mark.parametrize("backend", ["cursor", "codex"])
def test_backends_report_missing_native_image_instead_of_silently_dropping_it(monkeypatch, tmp_path, backend):
    from bridge.config import AppConfig
    if backend == "cursor":
        from bridge.cursor.runtime import CursorRuntime
        cls = CursorRuntime
    else:
        from bridge.codex.runtime import CodexRuntime
        cls = CodexRuntime
    runtime = cls.__new__(cls)
    runtime.config = AppConfig(workspace=tmp_path)
    if backend == "codex":
        monkeypatch.setattr(runtime, "binary", lambda: Path("codex.exe"))
    missing = str(tmp_path / "deleted.png")
    with pytest.raises(FileNotFoundError, match="视觉输入文件不存在") as error:
        runtime.send("查看截图", image_paths=[missing])
    assert missing in str(error.value)
