from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from dataclasses import dataclass, field
from typing import Any

DOC_LINK_RE = re.compile(r"""https?://[^\s`<>()（）\[\]{}"'，。；、！]+""", re.I)
DOC_PATH_RE = re.compile(r"/(docx|docs?|wiki|file|sheets?|base|bitable)/([A-Za-z0-9_-]+)/?", re.I)
CLOUD_KINDS = {"doc", "sheet", "bitable", "wiki", "drive"}
CLOUD_LABELS = {"doc": "在线文档", "sheet": "在线表格", "bitable": "多维表格",
                "wiki": "知识库链接", "drive": "云盘文件"}
SHEET_SUFFIXES = {".xlsx", ".xlsm", ".xls", ".xlsb", ".csv", ".tsv", ".ods"}


def file_label(name: str) -> str:
    return "表格文件" if Path(name).suffix.lower() in SHEET_SUFFIXES else "文件"


UNSAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MAX_DOC_LINKS = 6


MESSAGE_ID_PREFIX = "om_"
THREAD_ID_PREFIX = "omt_"

_RAW_EVENT = threading.local()


@dataclass
class Attachment:
    kind: str
    key: str = ""
    name: str = ""
    url: str = ""
    category: str = ""
    token: str = ""
    local_path: str = ""
    visual_path: str = ""
    error: str = ""
    retryable: bool = False
    source_message_id: str = ""
    sheet_id: str = ""
    cell_range: str = ""
    view_id: str = ""
    deferred_ref: str = ""
    visual_input: bool = True
    table_id: str = ""
    transcript: str = ""
    resume: str = ""
    note: str = ""
    # Merged resources are fetched through the outer container, while provenance
    # stays attached to the original child message.
    resource_message_id: str = ""


@dataclass
class QuotedTurn:
    message_id: str
    sender: str
    text: str
    attachments: list[Attachment] = field(default_factory=list)
    create_time: int = 0
    message_type: str = ""
    mention_names: str = ""
    upper_message_id: str = ""


@dataclass
class ParsedMessage:
    text: str
    attachments: list[Attachment] = field(default_factory=list)
    quoted: list[QuotedTurn] = field(default_factory=list)
    quote_more: bool = False
    # None keeps the existing text-message routing; posts explicitly opt in only
    # when their structure is safe for bridge commands.
    control_text: str | None = None
    mention_ids: list[str] = field(default_factory=list)

    @property
    def images(self) -> list[Attachment]:
        return [
            item for item in self.attachments
            if item.visual_input and not item.error and not item.deferred_ref
            and (item.visual_path or (item.kind == "image" and item.local_path))
        ]

    @property
    def files(self) -> list[Attachment]:
        return [
            item
            for item in self.attachments
            if item.kind in {"file", "media", "audio", "doc"} and item.local_path
        ]


def _safe_name(name: str, fallback: str = "file") -> str:
    cleaned = UNSAFE_NAME_RE.sub("_", (name or "").strip()) or fallback
    return cleaned[:160]


_CARD_SKIP_KEYS = {
    "tag",
    "type",
    "schema",
    "template",
    "template_id",
    "token",
    "img_key",
    "image_key",
    "file_key",
    "action_type",
    "flex_mode",
    "width",
    "horizontal_spacing",
    "vertical_spacing",
    "background_style",
    "text_align",
    "text_size",
    "margin",
    "padding",
    "icon",
    "ud_icon",
    "element_id",
    "lang",
    "locale",
    "timezone",
    "format",
    "mode",
    "text_color",
    "lines",
    "max_rows",
    "behaviors",
    "confirm",
    "hover_tips",
    "disabled",
    "selected",
    "required",
    "weight",
    "direction",
    "vertical_align",
    "horizontal_align",
    "background_color",
    "action_id",
}

_CARD_SKIP_VALUES = {
    "plain_text",
    "lark_md",
    "markdown",
    "div",
    "button",
    "action",
    "column_set",
    "column",
    "note",
    "hr",
    "img",
    "person",
    "blue",
    "red",
    "green",
    "grey",
    "gray",
    "orange",
    "turquoise",
    "violet",
    "carmine",
    "indigo",
    "purple",
    "wathet",
    "yellow",
    "default",
    "primary",
    "danger",
    "text",
    "flow",
    "bisect",
    "none",
    "stretch",
    "weighted",
    "true",
    "false",
}

_CARD_URL_KEYS = {"url", "href", "pc_url", "android_url", "ios_url"}


def _card_string_kept(key: str, text: str) -> bool:
    cleaned = text.strip()
    if not cleaned or key in _CARD_SKIP_KEYS:
        return False
    if cleaned.lower() in _CARD_SKIP_VALUES:
        return False
    if cleaned.startswith(("img_", "ou_", "cli_", "om_")):
        return False
    if key in _CARD_URL_KEYS or cleaned.startswith(("http://", "https://")):
        return cleaned.startswith(("http://", "https://"))
    if re.fullmatch(r"\d{6,}", cleaned):
        return True
    if re.fullmatch(r"[A-Za-z0-9_.:/#-]{1,48}", cleaned):
        return False
    return True


def _walk_card_text(value: Any, depth: int = 0) -> list[str]:
    """卡片标题取到之后，继续读正文和按钮链接。"""
    if depth > 12 or value is None:
        return []
    if isinstance(value, list):
        found: list[str] = []
        for item in value:
            found.extend(_walk_card_text(item, depth + 1))
        return found
    if not isinstance(value, dict):
        return []
    found = []
    for key, item in value.items():
        key_text = str(key)
        if isinstance(item, str) and _card_string_kept(key_text, item):
            found.append(item.strip())
            continue
        found.extend(_walk_card_text(item, depth + 1))
    return found


def _interactive_text(content_obj: dict[str, Any]) -> str:
    seen: set[str] = set()
    lines: list[str] = []
    for piece in _walk_card_text(content_obj):
        if piece in seen:
            continue
        seen.add(piece)
        lines.append(piece)
    return "\n".join(lines)


def _walk_text(value: Any, depth: int = 0) -> str:
    if depth > 8 or value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [_walk_text(item, depth + 1) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        chunks = []
        for key in ("title", "text", "content", "name"):
            piece = _walk_text(value.get(key), depth + 1)
            if piece and piece not in chunks:
                chunks.append(piece)
        if not chunks:
            for item in value.values():
                piece = _walk_text(item, depth + 1)
                if piece and piece not in chunks:
                    chunks.append(piece)
        return "\n".join(chunks)
    return ""


def _parse_content(raw: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
    except (ValueError, TypeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _render_post(content_obj: dict[str, Any], compact_quotes=False) -> tuple[str, list[Attachment]]:
    from bridge.feishu.media.rich_post import render_post

    result = render_post(content_obj, compact_quotes=compact_quotes)
    return result.text, result.attachments


def extract_doc_links(text: str) -> list[Attachment]:
    found: list[Attachment] = []
    seen: set[tuple[str, ...]] = set()
    for match in DOC_LINK_RE.finditer(text or ""):
        url = match.group(0).rstrip(".,;!！")
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower()
            if (parsed.username is not None or parsed.password is not None or parsed.port is not None
                    or not any(host == domain or host.endswith("." + domain) for domain in ("feishu.cn", "larksuite.com"))):
                continue
        except ValueError:
            continue
        target = DOC_PATH_RE.fullmatch(parsed.path)
        if not target:
            continue
        category, token = target.groups()
        category = category.lower()
        params = parse_qs(parsed.query)
        sheet, area, table, view = (params.get(k, [""])[0] for k in ("sheet", "range", "table", "view"))
        kind = {"sheets": "sheet", "sheet": "sheet", "base": "bitable", "bitable": "bitable",
                "wiki": "wiki", "file": "drive"}.get(category, "doc")
        key = (host, category if kind == "doc" else kind, token, sheet, area, table, view, parsed.fragment)
        if key in seen:
            continue
        seen.add(key)
        found.append(Attachment(kind=kind, name=f"{category}_{token[:12]}", url=url, category=category,
                                token=token, sheet_id=sheet, cell_range=area, table_id=table, view_id=view))
        if len(found) >= MAX_DOC_LINKS:
            break
    return found


def _is_message_id(value: str) -> bool:
    return bool(value) and value.startswith(MESSAGE_ID_PREFIX) and len(value) > 4


def _is_thread_id(value: str) -> bool:
    return bool(value) and value.startswith(THREAD_ID_PREFIX) and len(value) > 5


def keep_quote_event_fields() -> None:
    """SDK 反序列化会丢掉未声明字段；引用回复的 quote.message_id 必须留下来。"""
    from lark_oapi.api.im.v1.model.event_message import EventMessage
    from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1Data

    if getattr(EventMessage, "_feishu_quote_patched", False):
        return
    EventMessage.quote = None
    EventMessage._types["quote"] = dict
    P2ImMessageReceiveV1Data.quote = None
    P2ImMessageReceiveV1Data._types["quote"] = dict
    EventMessage._feishu_quote_patched = True


def attach_raw_event_hook(event_handler: Any) -> None:
    original = getattr(event_handler, "_do_without_validation", None)
    if not callable(original) or getattr(event_handler, "_feishu_raw_hooked", False):
        return

    def _wrapped(payload: bytes) -> Any:
        try:
            _RAW_EVENT.payload = json.loads(payload.decode("utf-8"))
        except Exception:
            _RAW_EVENT.payload = None
        try:
            return original(payload)
        finally:
            _RAW_EVENT.payload = None

    event_handler._do_without_validation = _wrapped
    event_handler._feishu_raw_hooked = True


def take_raw_event() -> Any:
    return getattr(_RAW_EVENT, "payload", None)


def parse_message(data: Any, mentions: Any = None) -> ParsedMessage:
    message = data.event.message
    message_type = message.message_type or ""
    content_obj = _parse_content(message.content or "{}")
    source_id = str(getattr(message, "message_id", "") or "")
    if mentions is None:
        mentions = getattr(message, "mentions", None)
    parsed = _parse_typed_content(message_type, content_obj, source_id, strict=True, compact_quotes=True, mentions=mentions)
    return parsed


def _parse_typed_content(
    message_type: str,
    content_obj: dict[str, Any],
    source_message_id: str,
    *,
    strict: bool,
    compact_quotes: bool = False,
    mentions: Any = None,
) -> ParsedMessage:
    text_parts: list[str] = []
    attachments: list[Attachment] = []
    post = None

    if message_type == "text":
        text_parts.append(str(content_obj.get("text") or ""))
    elif message_type == "image":
        image_key = str(content_obj.get("image_key") or "")
        if image_key:
            attachments.append(Attachment(kind="image", key=image_key, name=f"{image_key}.jpg"))
    elif message_type in {"file", "audio", "folder"}:
        file_key = str(content_obj.get("file_key") or "")
        fallback = "文件夹" if message_type == "folder" else f"{file_key or 'file'}.bin"
        file_name = str(content_obj.get("file_name") or fallback)
        if file_key:
            attachments.append(
                Attachment(kind=message_type, key=file_key, name=file_name)
            )
    elif message_type == "media":
        file_key = str(content_obj.get("file_key") or "")
        file_name = str(content_obj.get("file_name") or f"{file_key or 'video'}.mp4")
        if file_key:
            attachments.append(Attachment(kind="media", key=file_key, name=file_name))
        image_key = str(content_obj.get("image_key") or "")
        if image_key:
            attachments.append(
                Attachment(kind="image", key=image_key, name=f"{image_key}_cover.jpg")
            )
    elif message_type == "sticker":
        file_key = str(content_obj.get("file_key") or content_obj.get("image_key") or "")
        if file_key:
            attachments.append(Attachment(kind="image", key=file_key, name=f"{file_key}.png"))
        else:
            text_parts.append("[表情]")
    elif message_type == "interactive":
        text_parts.append(_interactive_text(content_obj) or "[飞书卡片]")
    elif message_type == "merge_forward":
        text_parts.append("[合并转发]")
        attachments.append(Attachment(kind="merge", key=source_message_id, name="合并转发"))
    elif message_type in {"share_chat", "share_user"}:
        title = str(content_obj.get("chat_name") or content_obj.get("name") or content_obj.get("user_name") or "")
        text_parts.append(title or f"[{message_type}]")
    elif message_type == "post":
        from bridge.feishu.media.rich_post import render_post

        post = render_post(content_obj, source_message_id, mentions, compact_quotes=compact_quotes)
        text_parts.append(post.text)
        attachments.extend(post.attachments)
    else:
        extra_text = _walk_text(content_obj).strip()
        if strict:
            raise ValueError(message_type)
        text_parts.append(extra_text or f"[消息类型: {message_type}]")

    text = "".join(text_parts)
    attachments.extend(extract_doc_links("\n".join(post.link_texts) if post is not None else text))
    for item in attachments:
        if not item.source_message_id:
            item.source_message_id = source_message_id
    return ParsedMessage(text=text, attachments=attachments,
                         control_text=post.control_text if post is not None else None,
                         mention_ids=post.mention_ids if post is not None else [])


def sender_is_bot(data: Any) -> bool:
    """这条消息是机器人发的。"""
    sender = getattr(getattr(data, "event", None), "sender", None)
    return str(getattr(sender, "sender_type", "") or "").strip().lower() in {"app", "bot"}


def message_sender_open_id(data: Any) -> str:
    sender = getattr(getattr(data, "event", None), "sender", None)
    ident = getattr(sender, "sender_id", None)
    open_id = str(getattr(ident, "open_id", "") or "").strip()
    if open_id:
        return open_id
    raw = getattr(data, "_raw_event", None)
    if isinstance(raw, dict):
        event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
        raw_sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        raw_id = raw_sender.get("sender_id") if isinstance(raw_sender.get("sender_id"), dict) else {}
        return str(raw_id.get("open_id") or "").strip()
    return ""


HISTORY_MEDIA_KINDS = {"image", "file", "media", "audio"}
