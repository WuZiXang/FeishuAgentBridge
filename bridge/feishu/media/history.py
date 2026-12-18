from __future__ import annotations

import hashlib
import json
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from bridge.feishu.intake import _mention_open_id
from bridge.feishu.media.attachments import (
    inbox_dir,
    _quoted_body,
    download_resource,
    expand_merge,
    write_text_parts,
)
from bridge.feishu.media.parse import (
    Attachment,
    HISTORY_MEDIA_KINDS,
    CLOUD_KINDS,
    CLOUD_LABELS,
    file_label,
    _is_thread_id,
    _parse_content,
    _parse_typed_content,
    _safe_name,
)
from bridge.feishu.media.quotes import (
    MessageFilter,
    _get_quote_messages,
    _message_items,
    _sender_name,
    request_original_card,
)

HISTORY_DEFAULT = 200
HISTORY_MAX = 500
HISTORY_EXCERPT = 120
HISTORY_DOWNLOAD_MAX = 5
HISTORY_THREAD_PAGE = 40
HISTORY_BODY_EXCERPT = 2400
MAX_HISTORY_FOLDER_ITEMS = 80

HISTORY_OPEN_KINDS = HISTORY_MEDIA_KINDS | {"merge", "detail", "folder"}
_CODE_FENCE_RE = re.compile(r"^[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})(.*)$")


class HistoryFetchError(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def _history_error(code: Any, msg: Any) -> str:
    value = str(code or "")
    if value == "230027":
        return (
            "读不到群历史：应用还没有「获取群组中所有消息」（im:message.group_msg）。"
            "开通并发布后才能读没 @ 机器人的消息。"
        )
    if value == "230002":
        return "读不到群历史：机器人不在这个群里。"
    if value == "231203":
        return "读不到群历史：这个群开了保密模式，禁止复制消息。"
    if value == "230073":
        return "有些历史话题对机器人不可见。可能是进群前的话题，或群设置了新成员不能看历史。"
    return f"读取历史消息失败 code={value} msg={msg}"


def _history_ms(raw: Any) -> int:
    try:
        value = int(str(raw or "").strip() or "0")
    except ValueError:
        return 0
    if value <= 0:
        return 0
    if value < 10_000_000_000:
        value *= 1000
    return value


def _history_mentions(message: Any) -> list[tuple[str, str, str]]:
    found = []
    for item in getattr(message, "mentions", None) or []:
        found.append(
            (
                str(getattr(item, "key", "") or ""),
                str(getattr(item, "name", "") or ""),
                _mention_open_id(item),
            )
        )
    return found


def _history_label(kind: str) -> str:
    return {
        "image": "图片",
        "file": "附件",
        "media": "视频",
        "audio": "语音",
        "merge": "合并转发",
        "detail": "代码块",
        "folder": "文件夹",
    }.get(kind, "附件")


def _history_without_code(text: str) -> tuple[str, bool]:
    lines: list[str] = []
    fence = ""
    preview = ""
    found = False
    for line in (text or "").splitlines():
        marker = _CODE_FENCE_RE.match(line)
        if not fence:
            if marker:
                fence = marker.group(1)
                found = True
                preview = ""
            else:
                lines.append(line)
        elif marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence) and not marker.group(2).strip():
            lines.append(preview)
            fence = ""
        elif not preview and line.strip():
            preview = line.strip().removeprefix("> ")
            if len(preview) > 40:
                preview = preview[:39] + "…"
    if fence:
        lines.append(preview)
    return "\n".join(lines), found


def history_excerpt(text: str, cap: int = HISTORY_EXCERPT) -> tuple[str, bool]:
    """Bound visible prose/code previews while leaving full details addressable."""
    text, has_code = _history_without_code(text)
    text = " ".join(text.split())
    if len(text) > cap:
        text = text[: max(0, cap - 1)] + ("…" if cap else "")
    return text, has_code


def _history_media_tag(ref: str, media: dict[str, Any]) -> str:
    kind = str(media.get("kind") or "")
    if kind == "merge":
        return f"[合并转发 {ref}]"
    if kind == "detail":
        return f"[{media.get('name') or '完整消息'} {ref}]"
    if kind == "folder":
        return f"[文件夹 {ref} {media.get('name') or ''}]".rstrip()
    name = str(media.get("name") or "").strip()
    label = "表格文件" if kind == "file" and file_label(name) == "表格文件" else _history_label(kind)
    key = str(media.get("key") or "")
    if kind != "image" and name and name != key and not name.startswith(key):
        return f"[{label} {ref} {name}]"
    return f"[{label} {ref}]"


def _history_text_and_media(message: Any, *, mention_ids: list[str] | None = None) -> tuple[str, list[dict[str, str]], str]:
    if getattr(message, "deleted", False):
        return "[已撤回]", [], ""
    msg_type = str(getattr(message, "msg_type", None) or getattr(message, "message_type", None) or "text")
    body = getattr(message, "body", None)
    raw = ""
    if body is not None:
        raw = str(getattr(body, "content", "") or "")
    elif getattr(message, "content", None):
        raw = str(message.content)
    content_obj = _parse_content(raw)
    message_id = str(getattr(message, "message_id", "") or "")
    parsed = _parse_typed_content(msg_type, content_obj, message_id, strict=False,
                                 mentions=getattr(message, "mentions", None))
    text = (parsed.text or "").strip()
    media: list[dict[str, str]] = []
    for item in parsed.attachments:
        if item.kind in CLOUD_KINDS:
            media.append({"kind": "link", "url": item.url})
            continue
        if item.kind not in HISTORY_MEDIA_KINDS | {"folder"} or not item.key:
            continue
        entry = {"kind": item.kind, "key": item.key, "name": item.name or ""}
        if item.source_message_id and item.source_message_id != message_id:
            entry["message_id"] = item.source_message_id
        if item.resource_message_id:
            entry["resource_message_id"] = item.resource_message_id
        media.append(entry)
    if msg_type == "merge_forward" and message_id:
        media.append({"kind": "merge", "key": message_id, "name": "合并转发"})
        text = "[合并转发]"
    else:
        text, has_code = _history_without_code(text)
        if (has_code or len(text) > HISTORY_EXCERPT) and message_id:
            media.append({"kind": "detail", "key": message_id, "name": "代码块" if has_code else "完整消息"})
    if not text and not media:
        kinds = [item.kind for item in parsed.attachments]
        if "doc" in kinds:
            text = "[飞书文档]"
        elif kinds:
            text = "[附件]"
        else:
            text = "[空消息]"
    from bridge.feishu.mentions import (
        apply_mention_keys,
        apply_self_as_you,
        current_bot,
        mention_entries,
        names_line,
        remember_mentions,
    )

    bot_open_id = current_bot()
    entries = mention_entries(message, included_ids=parsed.mention_ids if msg_type == "post" else None)
    if mention_ids is not None:
        mention_ids.extend(parsed.mention_ids if msg_type == "post" else [entry.open_id for entry in entries if entry.open_id])
    remember_mentions(entries, bot_open_id)
    if msg_type != "post":
        text = apply_mention_keys(text, entries, bot_open_id)
        text = apply_self_as_you(text, entries, bot_open_id)
    from bridge.feishu.rules import MENTION_RE

    text = MENTION_RE.sub("", text)
    text, _has_code = history_excerpt(text)
    return text, media, names_line(entries, bot_open_id)


def _history_record(message: Any) -> dict[str, Any]:
    sender = getattr(message, "sender", None)
    sender_id = str(getattr(sender, "id", "") or "")
    mention_ids: list[str] = []
    thread_id = str(getattr(message, "thread_id", "") or "")
    if not _is_thread_id(thread_id):
        thread_id = ""
    text, media, mention_names = _history_text_and_media(message, mention_ids=mention_ids)
    return {
        "message_id": str(getattr(message, "message_id", "") or ""),
        "sender_name": _sender_name(message),
        "sender_id": sender_id,
        "text": text,
        "mention_names": mention_names,
        "media": media,
        "create_ms": _history_ms(getattr(message, "create_time", None)),
        "thread_id": thread_id,
        "mention_ids": mention_ids,
    }


def _history_related(item: dict[str, Any], sender_open_id: str) -> bool:
    if not sender_open_id:
        return False
    if item.get("sender_id") == sender_open_id:
        return True
    return sender_open_id in (item.get("mention_ids") or [])


def render_history_page(
    items: list[dict[str, Any]],
    *,
    sender_open_id: str = "",
    limit: int = HISTORY_DEFAULT,
    truncated: bool = False,
    note: str = "",
    seq_base: int = 0,
    namespace: str = "",
    more: bool | None = None,
) -> tuple[str, dict[str, dict[str, str]]]:
    ordered = sorted(items, key=lambda item: (int(item.get("create_ms") or 0), str(item.get("message_id") or "")))
    if len(ordered) > limit:
        ordered = ordered[-limit:]
        truncated = True
    catalog: dict[str, dict[str, str]] = {}
    lines = []
    if not ordered:
        lines.append("没有读到消息。")
    else:
        start = _history_clock(int(ordered[0].get("create_ms") or 0))
        end = _history_clock(int(ordered[-1].get("create_ms") or 0))
        lines.append(
            f"最近 {len(ordered)} 条消息（上限 {HISTORY_MAX}）。"
            + (f"{start} 至 {end}。" if start else "")
        )
        if sender_open_id:
            lines.append(f"当前用户 open_id：{sender_open_id}。标了【与我有关】的是这个人发的，或 @ 了这个人。")
        lines.append(
            "图片、视频、语音、文件、代码块和合并转发只记录编号，没有下载。"
            f"需要看内容时调用 download_history_media，一次最多 {HISTORY_DOWNLOAD_MAX} 个。"
            "代码块行内只有摘要。合并转发里再套的合并转发会在读取时一起展开。"
        )
        if more is True:
            lines.append("还有更早的消息。要继续看，再次调用 read_group_messages，并带 continue=true。")
        elif more is False:
            lines.append("已经到最旧。")
        elif truncated:
            lines.append("已到读取上限，更早的没有读。")
        seq = seq_base
        for index, item in enumerate(ordered, start=1):
            related = _history_related(item, sender_open_id)
            clock = _history_clock(int(item.get("create_ms") or 0))
            prefix = "【与我有关】" if related else ""
            when = f"[{clock}] " if clock else ""
            body = str(item.get("text") or "")
            if len(body) > HISTORY_EXCERPT:
                body = body[: HISTORY_EXCERPT - 1] + "…"
            tags: list[str] = []
            message_id = str(item.get("message_id") or "")
            for media in item.get("media") or []:
                if not isinstance(media, dict):
                    continue
                kind = str(media.get("kind") or "")
                if kind == "link":
                    url = str(media.get("url") or "")
                    if url and url not in body and url not in tags:
                        tags.append(url)
                    continue
                key = str(media.get("key") or "")
                if kind not in HISTORY_OPEN_KINDS or not key or not message_id:
                    continue
                seq += 1
                spec = {
                    "message_id": media.get("message_id") or message_id,
                    "kind": kind,
                    "key": key,
                    "name": str(media.get("name") or ""),
                }
                if media.get("resource_message_id"):
                    spec["resource_message_id"] = media["resource_message_id"]
                ref = _history_ref(spec, namespace) if namespace else f"h{seq}"
                catalog[ref] = spec
                tags.append(_history_media_tag(ref, spec))
            if tags:
                body = f"{body} {' '.join(tags)}".strip()
            if not body:
                body = "[空消息]"
            line = f"{index}. {prefix}{when}{item.get('sender_name') or '未知发送者'}: {body}"
            names = str(item.get("mention_names") or "").strip()
            if names:
                line += "\n" + names
            lines.append(line)
    if note:
        lines.append(note)
    return "\n".join(lines), catalog


def render_history(
    items: list[dict[str, Any]],
    *,
    sender_open_id: str = "",
    limit: int = HISTORY_DEFAULT,
    truncated: bool = False,
    note: str = "",
) -> str:
    text, _catalog = render_history_page(
        items,
        sender_open_id=sender_open_id,
        limit=limit,
        truncated=truncated,
        note=note,
    )
    return text


def _normalize_history_ids(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    found: list[str] = []
    for item in raw or []:
        for piece in str(item).replace("，", ",").replace(",", " ").split():
            if piece and piece not in found:
                found.append(piece)
    return found


def history_temp_dir(chat_id: str) -> Path:
    folder = inbox_dir(chat_id) / "history"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def read_history_message(
    lark_client: Any,
    message_id: str,
    *,
    kind: str,
    resume: dict | None = None,
    check=None,
    allow_message: MessageFilter | None = None,
) -> tuple[str, list[Attachment], dict]:
    """按历史编号读一页正文。合并转发没读完时，第三个值是下一页游标。"""
    if kind == "merge":
        return expand_merge(lark_client, message_id, resume=resume, check=check, allow_message=allow_message)
    fetched = _get_quote_messages(lark_client, message_id, lambda _msg: None, strict=True, allow_message=allow_message)
    turns = [turn for turn, _ids, _thread in fetched if turn.message_id == message_id]
    if len(turns) == 1 and turns[0].message_id == message_id and turns[0].message_type != "merge_forward":
        turn = turns[0]
        files = [item for item in turn.attachments if (item.kind in HISTORY_MEDIA_KINDS | {"folder"} and item.key) or item.kind in CLOUD_KINDS]
        body = (turn.text or "").strip() or _quoted_body(turn)
        names = getattr(turn, "mention_names", "") or ""
        if names:
            body = f"{names}\n{body}" if body else names
        return body, files, {}
    raise ValueError("原消息已撤回或无法定位，请重新提供来源。")


def _read_history_folder(lark_client: Any, spec: dict, *, check=None) -> tuple[str, list[Attachment], dict]:
    """Only list immediate children when the model explicitly opens this ref."""
    from urllib.parse import quote, urlencode
    from bridge.feishu.media.cloud import _get_json

    message_id = str(spec.get("message_id") or "")
    resource_id = str(spec.get("resource_message_id") or message_id)
    key = str(spec.get("key") or "")
    if not message_id or not key:
        raise ValueError("文件夹缺少来源消息或资源编号。")
    if check:
        check()
    query = urlencode({"srctype": "message", "srcid": resource_id, "recursive": "false"})
    data = _get_json(lark_client, f"/open-apis/im/v1/files/{quote(key, safe='')}/folder?{query}")
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("文件夹接口没有返回目录项。")
    resume = json.loads(str(spec.get("resume") or "{}"))
    offset = max(0, int(resume.get("offset") or 0))
    page_size = MAX_HISTORY_FOLDER_ITEMS
    page = raw_items[offset : offset + page_size]
    children: list[Attachment] = []
    names: list[str] = []
    for raw in page:
        if not isinstance(raw, dict) or not isinstance(raw.get("file_key"), str) or not raw["file_key"]:
            continue
        name = str(raw.get("name") or raw.get("file_name") or raw["file_key"])
        kind = "folder" if raw.get("is_folder") is True else "file"
        children.append(Attachment(kind=kind, key=raw["file_key"], name=name,
                                   source_message_id=message_id, resource_message_id=resource_id))
        names.append(f"- {'文件夹' if kind == 'folder' else '文件'}：{name}")
    text = f"文件夹：{spec.get('name') or key}。只展开当前层，文件和子文件夹按新编号继续打开。"
    if names:
        text += "\n" + "\n".join(names)
    elif not raw_items:
        text += "\n[空文件夹]"
    total = data.get("all_count")
    try:
        missing = int(total or len(raw_items)) - len(raw_items)
    except (ValueError, TypeError):
        missing = 0
    if missing > 0:
        text += f"\n接口返回 {len(raw_items)} 个目录项，还有 {missing} 个没有返回。"
    next_resume = {"offset": offset + len(page)} if offset + len(page) < len(raw_items) else {}
    return text, children, next_resume


def _history_ref(spec: dict, namespace: str) -> str:
    # Stable across retries and concurrent pages; never alias the old RAM-only h1 numbers.
    key = json.dumps([namespace, spec], ensure_ascii=False, sort_keys=True).encode("utf-8")
    return "h-" + hashlib.sha256(key).hexdigest()[:24]


def register_source(catalog, namespace, message_id, kind, key, name, *, resource_message_id="", resume=""):
    spec = {"message_id": message_id, "kind": kind, "key": key, "name": name}
    if resource_message_id and resource_message_id != message_id:
        spec["resource_message_id"] = resource_message_id
    if resume:
        spec["resume"] = resume if isinstance(resume, str) else json.dumps(resume, ensure_ascii=False)
    ref = _history_ref(spec, namespace)
    catalog[ref] = spec
    return ref


def _next_history_ref(catalog: dict) -> str:
    best = 0
    for key in catalog:
        if isinstance(key, str) and key.startswith("h") and key[1:].isdigit():
            best = max(best, int(key[1:]))
    return f"h{best + 1}"


def queue_history_followups(
    catalog: dict | None,
    resume: dict | None,
    leftover_items: list[Attachment],
    namespace: str = "",
) -> list[str]:
    """把没展开的合并转发和没下载的附件编成新编号。"""
    if not isinstance(catalog, dict):
        return []
    notes: list[str] = []
    if resume and resume.get("queue"):
        head = str(resume.get("root_message_id") or resume["queue"][0])
        spec = {
            "message_id": head,
            "kind": "merge",
            "key": head,
            "name": "合并转发下一页",
            "resume": json.dumps(resume, ensure_ascii=False),
        }
        ref = _history_ref(spec, namespace) if namespace else _next_history_ref(catalog)
        catalog[ref] = spec
        notes.append(f"合并转发还有下一页，编号 {ref}。再调用 download_history_media。")
    for item in leftover_items:
        if item.kind in CLOUD_KINDS:
            notes.append(f"{CLOUD_LABELS[item.kind]} {item.url}")
            continue
        spec = {
            "message_id": item.source_message_id,
            "kind": item.kind,
            "key": item.key,
            "name": item.name or "",
        }
        if item.resource_message_id and item.resource_message_id != item.source_message_id:
            spec["resource_message_id"] = item.resource_message_id
        if item.resume:
            spec["resume"] = item.resume
        ref = _history_ref(spec, namespace) if namespace else _next_history_ref(catalog)
        catalog[ref] = spec
        notes.append(f"{_history_media_tag(ref, spec)}，可用 download_history_media 打开。")
    return notes


def _download_history_attachments(
    lark_client: Any,
    folder: Path,
    ref: str,
    attachments: list[Attachment],
) -> tuple[list[str], list[Attachment]]:
    lines: list[str] = []
    saved = 0
    leftover_items: list[Attachment] = []
    for item in attachments:
        if item.kind in CLOUD_KINDS | {"folder"}:
            leftover_items.append(item)
            continue
        if item.kind not in HISTORY_MEDIA_KINDS or not item.key or not item.source_message_id:
            continue
        if saved >= HISTORY_DOWNLOAD_MAX:
            leftover_items.append(item)
            continue
        dest = folder / f"{ref}_{saved}_{_safe_name(item.name or item.key, item.kind)}"
        try:
            path = download_resource(
                lark_client,
                message_id=item.resource_message_id or item.source_message_id,
                file_key=item.key,
                resource_type="image" if item.kind == "image" else "file",
                dest=dest,
            )
        except Exception as exc:
            leftover_items.append(item)
            lines.append(f"附件下载失败：{exc}")
            continue
        lines.append(f"{_history_label(item.kind)} {path}")
        saved += 1
    if leftover_items:
        lines.append(f"还有 {len(leftover_items)} 个附件没下载。")
    return lines, leftover_items


def download_history_media(
    lark_client: Any,
    chat_id: str,
    catalog: dict[str, dict[str, str]] | None,
    ids: Any,
    *,
    namespace: str = "",
    check=None,
    allow_message: MessageFilter | None = None,
) -> str:
    """按下一次补读给出的编号下载图片或附件。编号以外的文件标识不接受。"""
    if catalog is None:
        return "还没有可下载的历史图片或附件。先调用 read_group_messages。"
    catalog = catalog or {}
    if not catalog:
        return "这次历史里没有可下载的图片或附件。"
    chosen_all = _normalize_history_ids(ids)
    if not chosen_all:
        return "没有给出编号。请使用历史里标注的原样编号。"
    extra = chosen_all[HISTORY_DOWNLOAD_MAX:]
    chosen = chosen_all[:HISTORY_DOWNLOAD_MAX]
    if lark_client is None:
        return "飞书客户端还没就绪，下不了历史图片或附件。"
    downloaded: list[str] = []
    failed: list[str] = []
    checked: set[str] = set()
    folder = history_temp_dir(chat_id)
    if namespace:
        folder = Path(tempfile.mkdtemp(dir=folder, prefix="read_"))
    for ref in chosen:
        if check:
            check()
        spec = catalog.get(ref)
        if not isinstance(spec, dict):
            failed.append(f"- {ref} 没有这个编号。先重新读历史。")
            continue
        kind = str(spec.get("kind") or "")
        key = str(spec.get("key") or "")
        message_id = str(spec.get("message_id") or "")
        # 资源编号比一次会话轮次活得更久。再次读取时核对当前权限；
        # 合并转发的附件由外层转发消息授权。
        resource_id = str(spec.get("resource_message_id") or message_id)
        if kind not in {"merge", "detail"} and allow_message is not None and resource_id not in checked:
            try:
                _message_items(lark_client, resource_id, lambda _msg: None, strict=True, allow_message=allow_message)
            except (RuntimeError, ValueError) as exc:
                failed.append(f"- {ref} 无法确认来源消息：{exc}")
                continue
            checked.add(resource_id)
        if kind == "folder":
            try:
                body, children, next_folder = _read_history_folder(lark_client, spec, check=check)
            except Exception as exc:
                failed.append(f"- {ref} 文件夹读取失败：{exc}")
                continue
            followups = queue_history_followups(catalog, None, children, namespace)
            if next_folder:
                next_spec = dict(spec, resume=json.dumps(next_folder, ensure_ascii=False))
                next_ref = _history_ref(next_spec, namespace) if namespace else _next_history_ref(catalog)
                catalog[next_ref] = next_spec
                followups.append(f"文件夹还有下一页，编号 {next_ref}。再调用 download_history_media。")
            downloaded.append(f"- {ref} {body}\n" + "\n".join(followups))
            continue
        if kind in {"merge", "detail"}:
            if not message_id:
                failed.append(f"- {ref} 没有可读取的消息。")
                continue
            try:
                resume_obj = {}
                raw_resume = str(spec.get("resume") or "")
                if raw_resume:
                    resume_obj = json.loads(raw_resume)
                body, nested, next_resume = read_history_message(
                    lark_client,
                    message_id,
                    kind=kind,
                    resume=resume_obj or None,
                    check=check,
                    allow_message=allow_message,
                )
                dest = folder / f"{ref}_{'merge' if kind == 'merge' else 'code'}.md"
                paths = write_text_parts(dest, body)
            except Exception as exc:
                failed.append(f"- {ref} 读取失败：{exc}")
                continue
            excerpt = body
            excerpt_budget = HISTORY_BODY_EXCERPT // max(1, len(chosen))
            if len(excerpt) > excerpt_budget:
                excerpt = excerpt[:excerpt_budget] + "\n\n…（后面还有，完整内容在文件里）"
            label = spec.get("name") if kind == "detail" and spec.get("name") else _history_label(kind)
            block = f"- {ref} {label}\n{excerpt}\n文件：" + "；".join(str(item) for item in paths)
            if namespace:
                attached, leftover_items = [], nested
            else:
                attached, leftover_items = _download_history_attachments(lark_client, folder, ref, nested)
            if attached:
                block += "\n" + "\n".join(attached)
            followups = queue_history_followups(catalog, next_resume, leftover_items, namespace)
            if followups:
                block += "\n" + "\n".join(followups)
            downloaded.append(block)
            continue
        if kind not in HISTORY_MEDIA_KINDS or not key or not message_id:
            failed.append(f"- {ref} 没有可下载的文件。")
            continue
        resource_type = "image" if kind == "image" else "file"
        dest = folder / f"{ref}_{_safe_name(str(spec.get('name') or ref), ref)}"
        try:
            path = download_resource(
                lark_client,
                message_id=resource_id,
                file_key=key,
                resource_type=resource_type,
                dest=dest,
            )
        except Exception as exc:
            failed.append(f"- {ref} 下载失败：{exc}")
            continue
        label = file_label(str(path)) if kind == "file" else _history_label(kind)
        downloaded.append(f"- {ref} {label} {path}")
    lines: list[str] = []
    if downloaded:
        lines.append("已下载：")
        lines.extend(downloaded)
        lines.append("图片用 Read 打开后再识别。代码块和合并转发的正文在上面，过长时完整内容在文件里。这些文件在临时目录，没有放进发件箱。")
    lines.extend(failed)
    if extra:
        lines.append(f"一次最多 {HISTORY_DOWNLOAD_MAX} 个，未下载：{'、'.join(extra)}。")
    result = "\n".join(lines) if lines else "没有下载。"
    # A single merge or folder can return many lazy handles. Keep all of them
    # available to Read without putting the entire index into a tool response.
    if len(result) > 2 * HISTORY_BODY_EXCERPT:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="index_", suffix=".txt",
                                         dir=folder, delete=False) as index:
            index.write(result)
        preview = result[:HISTORY_BODY_EXCERPT].rsplit("\n", 1)[0]
        return f"{preview}\n… 完整文件、编号与读取结果可用 Read 查看：{index.name}"
    return result


def _history_clock(create_ms: int) -> str:
    if create_ms <= 0:
        return ""
    try:
        return datetime.fromtimestamp(create_ms / 1000).strftime("%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return ""


def _clamp_history_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = HISTORY_DEFAULT
    if value <= 0:
        value = HISTORY_DEFAULT
    return min(value, HISTORY_MAX)


def _page_messages(
    lark_client: Any,
    container_type: str,
    container_id: str,
    limit: int,
    page_token: str = "",
    *, check=None,
) -> tuple[list[Any], str]:
    from lark_oapi.api.im.v1 import ListMessageRequest

    results: list[Any] = []
    token = page_token
    next_token = ""
    seen_pages: set[str] = set()
    while len(results) < limit:
        seen_pages.add(token)
        builder = request_original_card(
            ListMessageRequest.builder()
            .container_id_type(container_type)
            .container_id(container_id)
            .page_size(min(50, max(1, limit - len(results))))
            .sort_type("ByCreateTimeDesc")
            .with_sender_name(True)
        )
        if token:
            builder = builder.page_token(token)
        if check:
            check()
        try:
            response = lark_client.im.v1.message.list(builder.build())
        except Exception as exc:
            raise HistoryFetchError(f"读取历史消息失败：{exc}") from exc
        if not response.success() or response.data is None:
            raise HistoryFetchError(_history_error(getattr(response, "code", ""), getattr(response, "msg", "")))
        items = list(getattr(response.data, "items", None) or [])
        results.extend(items)
        if not getattr(response.data, "has_more", False):
            next_token = ""
            break
        token = str(getattr(response.data, "page_token", "") or "")
        next_token = token
        if not token or token in seen_pages:
            next_token = ""
            break
        if not items or len(results) >= limit:
            break
    if len(results) > limit:
        results = results[:limit]
    return results, next_token


def fetch_chat_history(
    lark_client: Any,
    chat_id: str,
    *,
    limit: Any = HISTORY_DEFAULT,
    sender_open_id: str = "",
    related_to_me: bool = False,
    cursor: dict | None = None,
    seq_base: int = 0,
    namespace: str = "",
    skip_ids: set[str] | None = None,
    check=None,
    allow_message: MessageFilter | None = None,
) -> tuple[str, dict[str, dict[str, str]], dict, list[str]]:
    """读取一页会话消息。还有更早的内容时，返回的游标交给下一次 continue。"""
    cap = _clamp_history_limit(limit)
    if lark_client is None or not (chat_id or "").strip():
        return "当前没有会话，读不到历史消息。", {}, {}, []
    cursor = dict(cursor or {})
    continuing = bool(cursor)
    records: dict[str, dict[str, Any]] = {}
    note = ""
    chat_token = str(cursor.get("chat_token") or "")
    queued = [dict(item) for item in (cursor.get("threads") or []) if isinstance(item, dict) and item.get("id")]
    fresh_threads: list[dict[str, str]] = []
    seen_threads: set[str] = set()

    def absorb(message: Any) -> str:
        if allow_message is not None and not allow_message(message):
            return ""
        item = _history_record(message)
        message_id = str(item.get("message_id") or "")
        thread_id = str(item.get("thread_id") or "")
        if message_id and message_id not in records:
            records[message_id] = item
        return thread_id

    def pull_thread(thread_id: str, token: str) -> None:
        nonlocal note
        room = min(HISTORY_THREAD_PAGE, cap - len(records))
        if room <= 0:
            fresh_threads.append({"id": thread_id, "token": token})
            return
        if check:
            check()
        try:
            replies, reply_token = _page_messages(
                lark_client, "thread", thread_id, room, page_token=token, **({"check": check} if check else {})
            )
        except HistoryFetchError as exc:
            note = exc.text
            fresh_threads.append({"id": thread_id, "token": token})
            return
        for reply in replies:
            absorb(reply)
        if reply_token:
            fresh_threads.append({"id": thread_id, "token": reply_token})

    def take_roots(start_token: str, root_limit: int) -> None:
        nonlocal note, chat_token
        room = min(root_limit, cap - len(records))
        if room <= 0:
            if start_token:
                chat_token = start_token
            return
        if check:
            check()
        try:
            roots, root_token = _page_messages(
                lark_client, "chat", chat_id, room, page_token=start_token, **({"check": check} if check else {})
            )
        except HistoryFetchError as exc:
            note = exc.text
            if start_token:
                chat_token = start_token
            return
        chat_token = root_token
        pending_threads: list[str] = []
        for message in roots:
            thread_id = absorb(message)
            if thread_id and thread_id not in seen_threads:
                seen_threads.add(thread_id)
                pending_threads.append(thread_id)
        for thread_id in pending_threads:
            pull_thread(thread_id, "")

    if continuing and queued:
        for job in queued:
            if len(records) >= cap:
                fresh_threads.append({"id": str(job.get("id") or ""), "token": str(job.get("token") or "")})
                continue
            pull_thread(str(job.get("id") or ""), str(job.get("token") or ""))
    if not note and len(records) < cap and not continuing:
        take_roots("", cap)
    elif not note and len(records) < cap and continuing and chat_token:
        take_roots(chat_token, cap - len(records))

    next_cursor: dict[str, Any] = {}
    if fresh_threads:
        next_cursor["threads"] = fresh_threads
    if chat_token:
        next_cursor["chat_token"] = chat_token
    items = list(records.values())
    if related_to_me and sender_open_id:
        related_threads = {str(item.get("thread_id") or "") for item in items if _history_related(item, sender_open_id)}
        related_threads.discard("")
        items = [
            item
            for item in items
            if _history_related(item, sender_open_id) or str(item.get("thread_id") or "") in related_threads
        ]
    skip = {str(item) for item in (skip_ids or set()) if item}
    shown_ids: list[str] = []
    visible = []
    for item in items:
        message_id = str(item.get("message_id") or "")
        if message_id and message_id in skip:
            continue
        visible.append(item)
        if message_id:
            shown_ids.append(message_id)
    page_text, catalog = render_history_page(
        visible,
        sender_open_id=sender_open_id,
        limit=max(cap, len(visible)),
        note=note,
        seq_base=seq_base,
        namespace=namespace,
        more=None if note else bool(next_cursor),
    )
    if skip and items and not visible:
        page_text = "这一页的消息这次对话已经拿过了。\n" + page_text
    if not visible and next_cursor:
        page_text += "\n还有更早的消息。要继续看，再次调用 read_group_messages，并带 continue=true。"
    return page_text, catalog, next_cursor, shown_ids
