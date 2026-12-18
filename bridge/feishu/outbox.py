from __future__ import annotations

import hashlib
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
# 飞书上传文件的 file_type 只有 pdf/doc/xls/ppt/stream。docx、xlsx 等用 stream。
SPECIFIC_FILE_TYPES = {
    ".pdf": "pdf",
    ".doc": "doc",
    ".xls": "xls",
    ".ppt": "ppt",
}
DOC_EXTS = SPECIFIC_FILE_TYPES.keys() | {
    ".docx",
    ".xlsx",
    ".xlsm",
    ".pptx",
    ".txt",
    ".md",
    ".csv",
    ".rtf",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".zip",
}
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = 30 * 1024 * 1024
MAX_DOC_BYTES = 30 * 1024 * 1024
MAX_RETURN_IMAGES = 8
MAX_RETURN_VIDEOS = 3
MAX_RETURN_DOCS = 8
FEISHU_FILE_NAME_LIMIT = 50

SendFn = Callable[[str, dict[str, Any]], None]
PayloadStamp = tuple[int, bytes]
_DELIVER_LOCK = threading.Lock()


def ordinary_outbox_file(path: Path) -> bool:
    """只操作本轮目录内的普通单链接文件；目录被替换成联接时也拒绝。"""
    try:
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            and path.resolve() == path.absolute()
        )
    except (OSError, RuntimeError):
        return False


def snapshot_outbox(folder: Path) -> dict[str, tuple[int, int]]:
    found: dict[str, tuple[int, int]] = {}
    if not folder.is_dir():
        return found
    for path in folder.iterdir():
        if not ordinary_outbox_file(path):
            continue
        try:
            stat = path.stat()
            found[str(path.resolve())] = (stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            continue
    return found


def _is_cover(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".cover.jpg") or name.endswith(".cover.png")


def new_outbox_files(folder: Path, before: dict[str, tuple[int, int]]) -> list[Path]:
    if not folder.is_dir():
        return []
    found: list[Path] = []
    for path in folder.iterdir():
        if not ordinary_outbox_file(path):
            continue
        stat = path.stat()
        signature = (stat.st_size, stat.st_mtime_ns)
        if before.get(str(path.resolve())) == signature:
            continue
        found.append(path)
    found.sort(key=lambda item: item.stat().st_mtime_ns)
    return found


def drop_new_outbox_files(folder: Path | None, before: dict[str, tuple[int, int]]) -> list[str]:
    """发送者两项回传权限都没有时，删掉本轮新放进发件箱的文件并返回文件名。

    这一轮之前就在的文件不动。新文件留着的话，下一个有权限的人说话时会被当成他那一轮的顺带发出去。
    """
    if folder is None:
        return []
    dropped: list[str] = []
    for path in new_outbox_files(Path(folder), before):
        try:
            path.unlink()
        except OSError:
            continue
        dropped.append(path.name)
    return dropped


def select_txt_outbox_files(folder: Path, before: dict[str, tuple[int, int]]) -> tuple[list[Path], list[str]]:
    """一次选定本轮可发的 txt，同时清理其他新文件。删除失败也不会进入上传批次。"""
    selected = []
    excluded = []
    for path in new_outbox_files(folder, before):
        if path.suffix.lower() == ".txt":
            selected.append(path)
            continue
        excluded.append(path.name)
        try:
            path.unlink()
        except OSError:
            _remember(before, path)
    return selected, excluded


def _video_duration_ms(path: Path) -> int | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        completed = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    try:
        seconds = float((completed.stdout or "").strip())
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return int(seconds * 1000)


def _api_error(response: Any, action: str) -> RuntimeError:
    log_id = ""
    getter = getattr(response, "get_log_id", None)
    if callable(getter):
        log_id = str(getter() or "")
    return RuntimeError(
        f"{action}失败 code={getattr(response, 'code', '')} "
        f"msg={getattr(response, 'msg', '')} log_id={log_id}"
    )


def upload_image(lark_client: Any, path: Path) -> str:
    from lark_oapi.api.im.v1.model.create_image_request import CreateImageRequest
    from lark_oapi.api.im.v1.model.create_image_request_body import CreateImageRequestBody

    with path.open("rb") as handle:
        body = CreateImageRequestBody.builder().image_type("message").build()
        body.image = (path.name, handle, "application/octet-stream")
        request = CreateImageRequest.builder().request_body(body).build()
        response = lark_client.im.v1.image.create(request)
    if not response.success() or response.data is None or not response.data.image_key:
        raise _api_error(response, f"上传图片 {path.name}")
    return str(response.data.image_key)


def upload_file_type(path: Path) -> str:
    return SPECIFIC_FILE_TYPES.get(path.suffix.lower(), "stream")


def feishu_file_name(path: Path) -> str:
    name = path.name
    if len(name) <= FEISHU_FILE_NAME_LIMIT:
        return name
    suffix = path.suffix
    keep = FEISHU_FILE_NAME_LIMIT - len(suffix)
    if keep < 1:
        return name[:FEISHU_FILE_NAME_LIMIT]
    return path.stem[:keep] + suffix


def upload_video(lark_client: Any, path: Path) -> str:
    from lark_oapi.api.im.v1.model.create_file_request import CreateFileRequest
    from lark_oapi.api.im.v1.model.create_file_request_body import CreateFileRequestBody

    with path.open("rb") as handle:
        body = (
            CreateFileRequestBody.builder()
            .file_type("mp4")
            .file_name(path.name)
            .build()
        )
        duration = _video_duration_ms(path)
        if duration:
            body.duration = duration
        body.file = (path.name, handle, "application/octet-stream")
        request = CreateFileRequest.builder().request_body(body).build()
        response = lark_client.im.v1.file.create(request)
    if not response.success() or response.data is None or not response.data.file_key:
        raise _api_error(response, f"上传视频 {path.name}")
    return str(response.data.file_key)


def upload_document(lark_client: Any, path: Path) -> str:
    from lark_oapi.api.im.v1.model.create_file_request import CreateFileRequest
    from lark_oapi.api.im.v1.model.create_file_request_body import CreateFileRequestBody

    file_name = feishu_file_name(path)
    with path.open("rb") as handle:
        body = (
            CreateFileRequestBody.builder()
            .file_type(upload_file_type(path))
            .file_name(file_name)
            .build()
        )
        body.file = (file_name, handle, "application/octet-stream")
        request = CreateFileRequest.builder().request_body(body).build()
        response = lark_client.im.v1.file.create(request)
    if not response.success() or response.data is None or not response.data.file_key:
        raise _api_error(response, f"上传文档 {path.name}")
    return str(response.data.file_key)


def payload_stamp(path: Path) -> PayloadStamp | None:
    """文件还在写入时返回 None，避免把半截内容当成一份完整文件。"""
    try:
        size_before = path.stat().st_size
        hasher = hashlib.sha256()
        total = 0
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                hasher.update(chunk)
        size_after = path.stat().st_size
    except OSError:
        return None
    if size_before != size_after or total != size_after:
        return None
    return size_after, hasher.digest()


def _remember(before: dict[str, tuple[int, int]], path: Path) -> None:
    try:
        stat = path.stat()
    except OSError:
        return
    before[str(path.resolve())] = (stat.st_size, stat.st_mtime_ns)


class _AlreadySent(Exception):
    pass


def _settle_stamp(
    path: Path,
    emit: Callable[[str], None],
    attempts: int,
    pause: float,
) -> PayloadStamp | None:
    tries = max(1, attempts)
    for index in range(tries):
        stamp = payload_stamp(path)
        if stamp is not None:
            return stamp
        if index + 1 < tries and pause > 0:
            emit(f"文件仍在写入，稍后重试 {path.name}")
            time.sleep(pause)
    return None


def _prepare_upload(
    path: Path,
    before: dict[str, tuple[int, int]],
    sent: dict[str, PayloadStamp] | None,
    emit: Callable[[str], None],
    attempts: int = 1,
    pause: float = 0,
) -> PayloadStamp | None:
    stamp = _settle_stamp(path, emit, attempts, pause)
    if stamp is None:
        emit(f"文件仍在写入，这一轮没有发出去 {path.name}")
        return None
    key = str(path.resolve())
    if sent is not None and sent.get(key) == stamp:
        _remember(before, path)
        emit(f"内容未变，跳过重复回传 {path.name}")
        raise _AlreadySent()
    return stamp


def _note_failed(
    path: Path,
    before: dict[str, tuple[int, int]],
    sent: dict[str, PayloadStamp] | None,
    stamp: PayloadStamp | None,
) -> None:
    if stamp is not None:
        _mark_uploaded(path, before, sent, stamp)
        return
    _remember(before, path)


def _mark_uploaded(
    path: Path,
    before: dict[str, tuple[int, int]],
    sent: dict[str, PayloadStamp] | None,
    stamp: PayloadStamp,
) -> None:
    if sent is not None:
        sent[str(path.resolve())] = stamp
    _remember(before, path)


def deliver_outbox(
    lark_client: Any,
    folder: Path,
    before: dict[str, tuple[int, int]],
    send: SendFn,
    log: Callable[[str], None] | None = None,
    sent: dict[str, PayloadStamp] | None = None,
    only: Path | None = None,
    settle_attempts: int = 4,
    settle_pause: float = 0.4,
    *,
    files: list[Path] | None = None,
    delivered: set[str] | None = None,
) -> list[str]:
    """上传本次新增的图片、mp4 和文档。封面文件（*.cover.jpg/png）只作为视频封面。

    sent 记下已经尝试过的内容指纹。同一份字节再扫到会跳过，包括上次发送报错的那一份。
    only 只上传这一个文件，不带动发件箱里的其它文件。
    files 是调用方已按本轮权限选定的批次，包含空批次；给出时不再扫描目录。
    """
    emit = log or (lambda _msg: None)
    errors: list[str] = []
    with _DELIVER_LOCK:
        return _deliver_outbox_locked(
            lark_client,
            new_outbox_files(folder, before) if files is None else [
                path for path in files if path.parent == folder and ordinary_outbox_file(path)
            ],
            before,
            send,
            emit,
            sent,
            errors,
            only,
            settle_attempts,
            settle_pause,
            delivered,
        )


def _deliver_outbox_locked(
    lark_client: Any,
    files: list[Path],
    before: dict[str, tuple[int, int]],
    send: SendFn,
    emit: Callable[[str], None],
    sent: dict[str, PayloadStamp] | None,
    errors: list[str],
    only: Path | None = None,
    settle_attempts: int = 4,
    settle_pause: float = 0.4,
    delivered: set[str] | None = None,
) -> list[str]:
    if only is not None:
        wanted = Path(only).resolve()
        files = [item for item in files if item.resolve() == wanted]
    images = [item for item in files if item.suffix.lower() in IMAGE_EXTS and not _is_cover(item)]
    videos = [item for item in files if item.suffix.lower() == ".mp4"]
    documents = [item for item in files if item.suffix.lower() in DOC_EXTS]
    skipped = [
        item
        for item in files
        if item not in images and item not in videos and item not in documents and not _is_cover(item)
    ]
    image_hold: list[Path] = []
    video_hold: list[Path] = []
    doc_hold: list[Path] = []
    if len(images) > MAX_RETURN_IMAGES:
        errors.append(f"图片超过 {MAX_RETURN_IMAGES} 张，多出的未发送。")
        image_hold = images[MAX_RETURN_IMAGES:]
        images = images[:MAX_RETURN_IMAGES]
    if len(videos) > MAX_RETURN_VIDEOS:
        errors.append(f"视频超过 {MAX_RETURN_VIDEOS} 个，多出的未发送。")
        video_hold = videos[MAX_RETURN_VIDEOS:]
        videos = videos[:MAX_RETURN_VIDEOS]
    if len(documents) > MAX_RETURN_DOCS:
        errors.append(f"文档超过 {MAX_RETURN_DOCS} 个，多出的未发送。")
        doc_hold = documents[MAX_RETURN_DOCS:]
        documents = documents[:MAX_RETURN_DOCS]
    for path in image_hold + video_hold + doc_hold:
        _remember(before, path)
    if skipped:
        names = "、".join(item.name for item in skipped[:6])
        if len(skipped) > 6:
            names += f" 等 {len(skipped)} 个"
        errors.append(f"未发送（只回传图片、mp4 和文档）：{names}")
    for path in skipped:
        _remember(before, path)

    for path in images:
        stamp = None
        try:
            size = path.stat().st_size
            if size <= 0:
                raise RuntimeError("文件是空的")
            if size > MAX_IMAGE_BYTES:
                raise RuntimeError("超过 10MB，飞书图片发不出去")
            stamp = _prepare_upload(
                path, before, sent, emit, settle_attempts, settle_pause
            )
            if stamp is None:
                errors.append(f"图片 {path.name} 还在写入，这一轮没有发出去。")
                continue
            image_key = upload_image(lark_client, path)
            send("image", {"image_key": image_key})
            _mark_uploaded(path, before, sent, stamp)
            if delivered is not None:
                delivered.add(path.name)
            emit(f"已回传图片 {path}")
        except _AlreadySent:
            continue
        except Exception as exc:
            _note_failed(path, before, sent, stamp)
            errors.append(f"图片 {path.name} 未发回飞书：{exc}")
            emit(f"回传图片失败 {path}: {exc}")

    for path in videos:
        stamp = None
        try:
            size = path.stat().st_size
            if size <= 0:
                raise RuntimeError("文件是空的")
            if size > MAX_VIDEO_BYTES:
                raise RuntimeError("超过 30MB，请缩短录屏")
            stamp = _prepare_upload(
                path, before, sent, emit, settle_attempts, settle_pause
            )
            if stamp is None:
                errors.append(f"视频 {path.name} 还在写入，这一轮没有发出去。")
                continue
            file_key = upload_video(lark_client, path)
            payload: dict[str, Any] = {"file_key": file_key}
            cover = _cover_for(path)
            if cover is not None and cover.stat().st_size <= MAX_IMAGE_BYTES:
                try:
                    payload["image_key"] = upload_image(lark_client, cover)
                except Exception as exc:
                    emit(f"视频封面上传失败，改为无封面发送 {cover}: {exc}")
            send("media", payload)
            _mark_uploaded(path, before, sent, stamp)
            if delivered is not None:
                delivered.add(path.name)
            emit(f"已回传视频 {path}")
        except _AlreadySent:
            continue
        except Exception as exc:
            _note_failed(path, before, sent, stamp)
            errors.append(f"视频 {path.name} 未发回飞书：{exc}")
            emit(f"回传视频失败 {path}: {exc}")

    for path in documents:
        stamp = None
        try:
            size = path.stat().st_size
            if size <= 0:
                raise RuntimeError("文件是空的")
            if size > MAX_DOC_BYTES:
                raise RuntimeError("超过 30MB，飞书文件发不出去")
            stamp = _prepare_upload(
                path, before, sent, emit, settle_attempts, settle_pause
            )
            if stamp is None:
                errors.append(f"文档 {path.name} 还在写入，这一轮没有发出去。")
                continue
            file_key = upload_document(lark_client, path)
            send("file", {"file_key": file_key})
            _mark_uploaded(path, before, sent, stamp)
            if delivered is not None:
                delivered.add(path.name)
            emit(f"已回传文档 {path}")
        except _AlreadySent:
            continue
        except Exception as exc:
            _note_failed(path, before, sent, stamp)
            errors.append(f"文档 {path.name} 未发回飞书：{exc}")
            emit(f"回传文档失败 {path}: {exc}")
    return errors


def _cover_for(video: Path) -> Path | None:
    for suffix in (".cover.jpg", ".cover.png"):
        candidate = video.with_name(video.stem + suffix)
        if ordinary_outbox_file(candidate) and candidate.stat().st_size > 0:
            return candidate
    return None
