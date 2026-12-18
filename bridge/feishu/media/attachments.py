from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import warnings
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from bridge.feishu.media.parse import (
    Attachment,
    HISTORY_MEDIA_KINDS,
    CLOUD_KINDS,
    CLOUD_LABELS,
    file_label,
    ParsedMessage,
    QuotedTurn,
    _safe_name,
)
from bridge.feishu.media.quotes import MessageFilter, _message_items, _to_quoted
from bridge.paths import INBOX_DIR, outbox_root

MAX_IMAGES = 6
MAX_FILES = 8
MAX_FILE_BYTES = 80 * 1024 * 1024
VOICE_INLINE_CHARS = 1200
DOWNLOAD_CHUNK_BYTES = 64 * 1024


class ResourceDownloadError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def _temporary_resource_failure(code: Any = None, status: Any = None) -> bool:
    return str(code) in {"429", "99991400", "99991500"} or (
        isinstance(status, int) and (status == 429 or status >= 500)
    )


@contextmanager
def _resource_stream(lark_client: Any, request: Any):
    """真实 SDK 默认把整个响应装入内存；这里只复用鉴权，资源正文按块读取。"""
    from lark_oapi.api.im.v1.resource.message_resource import MessageResource

    resource = lark_client.im.v1.message_resource
    if isinstance(resource, MessageResource):
        import requests
        from lark_oapi.core.http.transport import _build_header, _build_url
        from lark_oapi.core.model import RequestOption
        from lark_oapi.core.token import verify
        from lark_oapi.core.utils import Files

        config = resource.config
        option = RequestOption()
        verify(config, request, option)
        headers = _build_header(request, option, config)
        url = _build_url(config.domain, request.uri, request.paths)
        with requests.request(
            request.http_method.name, url, headers=headers, params=request.queries,
            timeout=config.timeout, stream=True,
        ) as response:
            if not 200 <= response.status_code < 300:
                # 错误正文也设上限，避免把网关 HTML 或错误响应全读进来。
                raw = b"".join(_bounded_chunks(response.iter_content(DOWNLOAD_CHUNK_BYTES), DOWNLOAD_CHUNK_BYTES))
                try:
                    failure = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    failure = {}
                code = failure.get("code", response.status_code) if isinstance(failure, dict) else response.status_code
                detail = failure.get("msg", "") if isinstance(failure, dict) else ""
                raise ResourceDownloadError(
                    f"下载飞书资源失败 code={code} status={response.status_code} {detail}".strip(),
                    retryable=_temporary_resource_failure(code, response.status_code),
                )
            # 用 SDK 自己的解析器保留原文件名。
            yield response.iter_content(DOWNLOAD_CHUNK_BYTES), Files.parse_file_name(response.headers)
        return
    response = resource.get(request)
    stream = getattr(response, "file", None)
    try:
        if not response.success() or stream is None:
            code = getattr(response, "code", "")
            status = getattr(getattr(response, "raw", None), "status_code", None)
            raise ResourceDownloadError(
                f"下载飞书资源失败 code={code} msg={getattr(response, 'msg', '')}",
                retryable=_temporary_resource_failure(code, status),
            )
        yield iter(lambda: stream.read(DOWNLOAD_CHUNK_BYTES), b""), getattr(response, "file_name", None)
    finally:
        if stream is not None:
            stream.close()


def _bounded_chunks(chunks: Any, limit: int):
    """用于错误响应，只保留开头，不继续消费未知长度的响应。"""
    remaining = limit
    for chunk in chunks:
        if not chunk:
            continue
        yield chunk[:remaining]
        remaining -= len(chunk)
        if remaining <= 0:
            return


def _chat_dirname(chat_id: str) -> str:
    return _safe_name(chat_id[-16:] if chat_id else "chat", "chat")


def inbox_dir(chat_id: str) -> Path:
    folder = INBOX_DIR / _chat_dirname(chat_id)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


INBOX_KEEP_DAYS = 7


def cleanup_old_files(
    root: Path, *, max_age_days: float = INBOX_KEEP_DAYS, now: float | None = None, per_turn: bool = False,
) -> int:
    """删掉 root 下修改时间早于 max_age_days 天的文件，再删空子目录。不跟随链接和目录联接。"""
    import os

    root = Path(root)
    if not root.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - max_age_days * 86400
    removed = 0
    visited: list[str] = []  # 遍历到时（删文件前）修改时间就早于截止时间的子目录
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        dirs[:] = [
            name
            for name in dirs
            if not os.path.islink(os.path.join(current, name))
            and not os.path.isjunction(os.path.join(current, name))
        ]
        if per_turn and Path(current) == root:
            # 刚复制的成品可能保留原文件的旧时间。活跃轮次的整个目录都跳过。
            expired = []
            for name in dirs:
                try:
                    if (root / name).stat().st_mtime < cutoff:
                        expired.append(name)
                except OSError:
                    continue
            dirs[:] = expired
            continue
        if Path(current) != root:
            try:
                if os.path.getmtime(current) < cutoff:
                    visited.append(current)
            except OSError:
                pass
        for name in files:
            path = os.path.join(current, name)
            try:
                if os.path.islink(path) or os.path.getmtime(path) >= cutoff:
                    continue
                os.remove(path)
                removed += 1
            except OSError:
                continue
    # 只删删文件之前就早于截止时间的空目录。刚建好、附件还在下载的空目录不能删。
    for current in reversed(visited):
        try:
            os.rmdir(current)
        except OSError:
            pass
    return removed


def outbox_dir(chat_id: str) -> Path:
    folder = outbox_root()
    folder.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=_chat_dirname(chat_id) + "-", dir=folder))


def _write_bytes(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path.resolve()


def download_resource(
    lark_client: Any,
    *,
    message_id: str,
    file_key: str,
    resource_type: str,
    dest: Path,
) -> Path:
    from lark_oapi.api.im.v1 import GetMessageResourceRequest

    request = (
        GetMessageResourceRequest.builder()
        .message_id(message_id)
        .file_key(file_key)
        .type(resource_type)
        .build()
    )
    partial: Path | None = None
    try:
        with _resource_stream(lark_client, request) as (chunks, name):
            if name and dest.suffix.lower() in {"", ".bin"}:
                dest = dest.with_name(f"{dest.stem[:48]}_{_safe_name(str(name), dest.name)}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            total = 0
            with tempfile.NamedTemporaryFile(prefix=dest.name + ".", suffix=".part", dir=dest.parent, delete=False) as output:
                partial = Path(output.name)
                for chunk in chunks:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_FILE_BYTES:
                        raise ResourceDownloadError(f"附件过大，超过 {MAX_FILE_BYTES // (1024 * 1024)}MB")
                    output.write(chunk)
            if not total:
                raise ResourceDownloadError(f"飞书资源为空 type={resource_type} key={file_key}")
            os.replace(partial, dest)
            partial = None
        return dest.resolve()
    except Exception as exc:
        if isinstance(exc, ResourceDownloadError):
            raise
        import requests
        if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                            requests.exceptions.ChunkedEncodingError, TimeoutError, ConnectionError)):
            raise ResourceDownloadError(f"下载飞书资源暂时失败：{exc}", retryable=True) from exc
        raise
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)


_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".ico", ".avif", ".heic", ".heif"}


def _visual_image(path: Path, *, required: bool = False, normalize: bool = True) -> Path | None:
    """保留原件；验证图片并生成后端可按扩展名识别的视觉副本。"""
    from PIL import Image, UnidentifiedImageError

    with path.open("rb") as stream:
        signature = stream.read(16)
    candidate = required or path.suffix.lower() in _IMAGE_SUFFIXES or signature.startswith(
        (b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"BM", b"II*\x00", b"MM\x00*", b"\x00\x00\x01\x00")
    ) or (signature.startswith(b"RIFF") and signature[8:12] == b"WEBP")
    partial: Path | None = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                image_format = image.format
                image.verify()
            with Image.open(path) as image:
                image.load()
                if not normalize:
                    return path
                suffix = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(image_format)
                if suffix:
                    if path.suffix.lower() == suffix or (image_format == "JPEG" and path.suffix.lower() == ".jpeg"):
                        return path
                    visual = path.with_name(path.stem + ".visual" + suffix)
                else:
                    visual = path.with_name(path.stem + ".visual.png")
                with tempfile.NamedTemporaryFile(prefix=visual.name + ".", suffix=".part", dir=visual.parent, delete=False) as output:
                    partial = Path(output.name)
                    if suffix:
                        with path.open("rb") as original:
                            shutil.copyfileobj(original, output, DOWNLOAD_CHUNK_BYTES)
                    else:
                        image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB").save(output, format="PNG")
                os.replace(partial, visual)
                partial = None
                return visual.resolve()
    except UnidentifiedImageError as exc:
        if not candidate:
            return None
        raise ValueError("图片格式无法识别或文件已损坏，原件已保留") from exc
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError(f"图片无法读取：{exc}；原件已保留") from exc
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)


MAX_MERGE_DEPTH = 4
MAX_MERGE_MESSAGES = 80
MERGE_TEXT_CAP = 100_000


def expand_merge(
    lark_client: Any,
    message_id: str,
    emit: Callable[[str], None] | None = None,
    *,
    resume: dict | None = None,
    check=None,
    allow_message: MessageFilter | None = None,
) -> tuple[str, list[Attachment], dict]:
    """按 upper_message_id 还原一页转发树；游标保留获取源和资源容器。"""
    emit = emit or (lambda _msg: None)
    resume = resume or {}
    root = str(resume.get("root_message_id") or (message_id if not resume else ""))
    jobs = [dict(job) for job in resume.get("jobs", []) if isinstance(job, dict) and job.get("id")]
    if not jobs:
        jobs = [{"id": str(mid), "fetch_id": str(mid)} for mid in resume.get("queue", []) if mid]
    if not jobs and message_id:
        jobs = [{"id": message_id, "fetch_id": message_id}]
    seen = {str(mid) for mid in resume.get("seen", []) if mid}
    deferred: list[dict[str, str]] = []
    by_id: dict[str, QuotedTurn] = {}
    children: dict[str, list[str]] = {}
    origins: dict[str, str] = {}
    loaded: set[str] = set()
    lines: list[str] = []
    attachments: list[Attachment] = []
    remaining = MAX_MERGE_MESSAGES

    def load(fetch_id: str) -> None:
        if fetch_id in loaded:
            return
        if check:
            check()
        fetched = _message_items(lark_client, fetch_id, emit, strict=True,
                                 allow_message=allow_message, include_forwarded=True)
        loaded.add(fetch_id)
        for item in fetched:
            turn, _next, _thread = _to_quoted(item)
            mid = turn.message_id
            if not mid:
                continue
            by_id[mid] = turn
            origins[mid] = fetch_id
            if mid == fetch_id:
                continue
            parent = turn.upper_message_id or fetch_id
            bucket = children.setdefault(parent, [])
            if mid not in bucket:
                bucket.append(mid)
        for bucket in children.values():
            bucket.sort(key=lambda mid: by_id[mid].create_time)

    def defer(mid: str, fetch_id: str) -> None:
        if mid and mid not in seen and not any(job["id"] == mid for job in deferred):
            deferred.append({"id": mid, "fetch_id": fetch_id})

    def take(mid: str, fetch_id: str, depth: int, path: set[str], *, host: bool = False) -> None:
        nonlocal remaining
        if mid in seen or mid in path:
            return
        if remaining <= 0 or depth >= MAX_MERGE_DEPTH:
            defer(mid, fetch_id)
            if depth >= MAX_MERGE_DEPTH:
                lines.append(f"[合并转发留到下一页] {mid}")
            return
        try:
            if mid not in by_id and mid not in children:
                load(fetch_id)
            turn = by_id.get(mid)
            is_merge = (turn is None and (host or mid in children)) or (turn is not None and turn.message_type == "merge_forward")
            if is_merge and mid not in children and not (turn and turn.upper_message_id):
                # Older API fixtures contain just immediate children. Real
                # flattened responses already have descendants in this map.
                load(mid)
        except (RuntimeError, ValueError) as exc:
            if mid == message_id and not resume:
                raise
            defer(mid, fetch_id)
            lines.append(f"[子消息读取失败，可重试] {exc}")
            return
        if not host:
            remaining -= 1
        seen.add(mid)
        if is_merge:
            if turn and turn.upper_message_id and not children.get(mid):
                lines.append(f"{turn.sender} 转发的合并消息中没有可见的子消息。")
            for child in children.get(mid, []):
                take(child, origins.get(child, fetch_id), depth + 1, path | {mid})
        elif turn is not None:
            if turn.mention_names:
                lines.append(turn.mention_names)
            lines.append(f"{turn.sender}: {turn.text or _quoted_body(turn)}")
            for item in turn.attachments:
                if (item.kind in HISTORY_MEDIA_KINDS | {"folder"} and item.key) or item.kind in CLOUD_KINDS:
                    if root and item.source_message_id == turn.message_id:
                        item.resource_message_id = root
                    attachments.append(item)

    for job in jobs:
        mid = str(job["id"])
        fetch_id = str(job.get("fetch_id") or mid)
        take(mid, fetch_id, 0, set(), host=mid == root)
    if not lines:
        lines.append("[合并转发里没有可读的消息]")
    if remaining <= 0 and deferred:
        lines.append("…（这一页已满，后面的在下一页）")
    nxt = ({"queue": [job["id"] for job in deferred], "jobs": deferred,
            "root_message_id": root, "seen": sorted(seen)} if deferred else {})
    return "\n\n".join(lines), attachments, nxt


def write_text_parts(dest: Path, text: str, cap: int = MERGE_TEXT_CAP) -> list[Path]:
    """超长正文拆成多个文件，不丢掉后半段。"""
    if len(text) <= cap:
        return [_write_bytes(dest, text.encode("utf-8"))]
    total = (len(text) + cap - 1) // cap
    paths: list[Path] = []
    for index in range(total):
        chunk = text[index * cap : (index + 1) * cap]
        part = dest.with_name(f"{dest.stem}_{index + 1}{dest.suffix}")
        header = f"第 {index + 1}/{total} 段\n\n"
        paths.append(_write_bytes(part, (header + chunk).encode("utf-8")))
    return paths


def materialize_attachments(
    lark_client: Any,
    *,
    chat_id: str,
    message_id: str,
    parsed: ParsedMessage,
    log: Any = None,
    allow_cloud: bool = True,
    allow_message: MessageFilter | None = None,
) -> ParsedMessage:
    """下载当前消息附件，重试其他消息的附件前重新检查访问范围。"""
    emit = log or (lambda _msg: None)
    folder = inbox_dir(chat_id)
    from uuid import uuid4
    stamp = uuid4().hex
    image_count = 0
    file_count = 0
    checked: set[str] = set()

    for index, item in enumerate(parsed.attachments, start=1):
        try:
            item.visual_path = ""
            item.retryable = False
            if item.deferred_ref:
                item.local_path = ""
                item.visual_input = False
                continue
            item.error = ""
            source_id = item.source_message_id or message_id
            resource_id = getattr(item, "resource_message_id", "") or source_id
            item.visual_input = source_id == message_id
            if item.kind in HISTORY_MEDIA_KINDS:
                item.local_path = ""
                item.note = ""
                if allow_message is not None and resource_id != message_id and resource_id not in checked:
                    _message_items(lark_client, resource_id, emit, strict=True, allow_message=allow_message)
                    checked.add(resource_id)
            if item.kind in CLOUD_KINDS:
                if not allow_cloud:
                    item.error = "发送者没有读飞书文档的权限"
                continue
            if item.kind == "image":
                if image_count >= MAX_IMAGES:
                    item.error = f"图片超过 {MAX_IMAGES} 张上限"
                    continue
                image_count += 1
                dest = folder / f"{stamp}_{index}_{_safe_name(item.name or item.key, 'image.jpg')}"
                item.local_path = str(
                    download_resource(
                        lark_client,
                        message_id=resource_id,
                        file_key=item.key,
                        resource_type="image",
                        dest=dest,
                    )
                )
                visual = _visual_image(Path(item.local_path), required=True, normalize=item.visual_input)
                if item.visual_input:
                    item.visual_path = str(visual)
                emit(f"已下载图片 {item.local_path}")
            elif item.kind in {"file", "media", "audio"}:
                if file_count >= MAX_FILES:
                    item.error = f"文件超过 {MAX_FILES} 个上限"
                    continue
                file_count += 1
                dest = folder / f"{stamp}_{index}_{_safe_name(item.name or item.key, item.kind)}"
                item.local_path = str(
                    download_resource(
                        lark_client,
                        message_id=resource_id,
                        file_key=item.key,
                        resource_type="file",
                        dest=dest,
                    )
                )
                emit(f"已下载{item.kind} {item.local_path}")
                if item.kind == "file" and item.visual_input:
                    visual = _visual_image(Path(item.local_path), normalize=image_count < MAX_IMAGES)
                    if visual is not None:
                        if image_count < MAX_IMAGES:
                            image_count += 1
                            item.visual_path = str(visual)
                        else:
                            item.note = f"图片视觉输入超过 {MAX_IMAGES} 张上限；本轮保留原文件，可按路径读取。"
                if item.kind == "audio" and source_id == message_id:
                    from bridge.asr import transcribe_audio

                    item.transcript = transcribe_audio(Path(item.local_path))
                    if item.transcript:
                        emit(f"已转写语音 {len(item.transcript)} 字")
                        if len(item.transcript) > VOICE_INLINE_CHARS:
                            path = _write_bytes(dest.with_suffix(".transcript.txt"), item.transcript.encode("utf-8"))
                            item.note = f"完整语音指令在 {path}，请读取后处理。"
                            item.transcript = ""
                    else:
                        emit("本机没有可用的语音转写，将把音频文件交给当前后端")
        except Exception as exc:
            item.error = str(exc)
            item.retryable = bool(getattr(exc, "retryable", False))
            if item.retryable:
                item.note = "资源暂时无法下载；本条尚未交付，下一条消息时会再尝试一次。"
            emit(f"附件处理失败 {item.kind} {item.name or item.key}: {exc}")
    return parsed


def _quoted_body(turn: QuotedTurn) -> str:
    if any(item.kind == "merge" for item in turn.attachments):
        return "[合并转发]"
    text = (turn.text or "").strip()
    if text:
        return text
    kinds = [item.kind for item in turn.attachments]
    if "image" in kinds:
        return "[图片]"
    if "media" in kinds:
        return "[视频/媒体]"
    if "audio" in kinds:
        return "[语音]"
    if "doc" in kinds:
        return "[飞书文档]"
    if kinds:
        return "[附件]"
    return "[空消息]"


def build_prompt(parsed: ParsedMessage, normalized_text: str, mention_names: str = "") -> str:
    lines: list[str] = []
    if parsed.quoted:
        lines.append(f"【飞书引用/回复的对话链，共 {len(parsed.quoted)} 条，请基于这些原文回答】")
        for index, turn in enumerate(parsed.quoted, start=1):
            body = _quoted_body(turn)
            names = getattr(turn, "mention_names", "") or ""
            if names:
                body = f"{body}\n{names}"
            lines.append(f"{index}. [{turn.sender}] {body}")
        if parsed.quote_more:
            lines.append("还有更早的引用。要继续看，调用 read_group_messages，并带 continue_quotes=true。")
        lines.append("")
        lines.append("【当前用户这条消息】")
    elif parsed.quote_more:
        lines.append("还有更早的引用。要继续看，调用 read_group_messages，并带 continue_quotes=true。")
        lines.append("")
        lines.append("【当前用户这条消息】")
    if normalized_text:
        lines.append(normalized_text)
    elif parsed.quoted:
        lines.append("请根据上面的飞书对话链回答。")
    else:
        kinds = {item.kind for item in parsed.attachments}
        if not kinds:
            lines.append("本条消息没有可读取的正文或附件。请说明需要处理的材料。")
        elif kinds <= {"image"}:
            lines.append("请分析这些图片。")
        elif "media" in kinds:
            lines.append("请查看这个视频/媒体文件。如果无法逐帧播放，请抽帧后再看。")
        elif kinds <= {"audio"}:
            lines.append("请按语音内容处理。")
        elif kinds & CLOUD_KINDS:
            lines.append("请确认收到的材料类型；已有明确任务时按要求读取。")
        else:
            lines.append("请确认附件的名称和类型；需要内容时按任务读取。")
    if mention_names:
        lines.append(mention_names)

    image_paths = [item.visual_path or item.local_path for item in parsed.images]
    file_items = [
        item for item in parsed.attachments if item.local_path
        and (item.kind != "image" or not item.visual_input or item.error or (item.visual_path and item.visual_path != item.local_path))
    ]
    failed = [item for item in parsed.attachments if item.error]

    extra: list[str] = []
    for item in parsed.attachments:
        if item.deferred_ref:
            extra.append(f"[{item.name or item.kind}] {item.deferred_ref}，需要时用 download_history_media 打开。")
        elif item.kind in CLOUD_KINDS:
            line = f"[{CLOUD_LABELS[item.kind]}] {item.url}"
            if line not in extra:
                extra.append(line)
        elif item.note and not item.local_path and not item.error:
            extra.append(f"[{item.name or item.kind}] {item.note}")
    if any(item.kind in CLOUD_KINDS for item in parsed.attachments):
        extra.append("需要正文时使用 read_feishu_document；按任务定位页签、区域或文档段落。")
    if image_paths:
        extra.append("图片已作为视觉输入附上，本地副本：")
        extra.extend(f"- {path}" for path in image_paths)
    if file_items:
        extra.append("其它附件已下载到本机，可用 Read 打开绝对路径：")
        for item in file_items:
            label = {
                "media": "视频",
                "audio": "音频",
                "doc": "云文档",
                "sheet": "表格",
                "bitable": "多维表格",
                "file": file_label(item.name) if file_label(item.local_path) == "文件" else "表格文件",
                "image": "图片原件" if item.visual_input else "引用图片",
                "merge": "合并转发",
            }.get(item.kind, item.kind)
            extra.append(f"- [{label}] {item.name or item.url or item.key}: {item.local_path}")
            if item.note:
                extra.append(item.note)
            if item.transcript and item.kind == "audio":
                extra.append("语音转写：\n" + item.transcript)
            elif item.kind == "audio" and not item.note:
                extra.append("本机没有转写出文字。请读这个音频文件，失败就说明原因，不要长时间重试。")
    if failed:
        extra.append("以下附件处理失败：")
        extra.extend(
            f"- {item.kind} {item.name or item.url or item.key}: {item.error} {item.note}".rstrip() for item in failed
        )
    if extra:
        lines.append("")
        lines.append("\n".join(extra))
    body = "\n".join(lines).strip()
    return body
