"""Feishu post rendering, with resource discovery following the displayed structure.

Keep Markdown parsing here: scanning its rendered string would turn code samples into
downloads and would miss reference links and Feishu's native Markdown extensions.
"""
from __future__ import annotations

import html
import json
import re
import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser
from types import SimpleNamespace
from typing import Any, TYPE_CHECKING

from markdown_it import MarkdownIt
from markdown_it.rules_inline.image import image as _image

if TYPE_CHECKING:
    from bridge.feishu.media.parse import Attachment


_LOCALE = re.compile(r"^[a-z]{2,3}[_-][a-z]{2,4}$", re.I)
_IMAGE_KEY = re.compile(r"img_[A-Za-z0-9_-]+\Z")
_AT = re.compile(r"<at\b(?P<attrs>[^<>]*?)(?:/\s*>|>(?P<label>.*?)</at\s*>)", re.I | re.S)
_MAX_DEPTH = 24
_MAX_NODES = 20000


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _folder(value: Any) -> bool:
    return value is True or value == 1 or (isinstance(value, str) and value.lower() == "true")


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError, RecursionError):
            return None
    return value


def _nonempty(value: Any, depth: int = 0) -> bool:
    if depth > _MAX_DEPTH:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_nonempty(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return any(_nonempty(value.get(key), depth + 1) for key in
                   ("text", "title", "content", "content_v2", "children", "files", "file_key", "image_key", "user_id", "href", "emoji_type"))
    return False


def _body(value: Any, depth: int = 0) -> dict[str, Any]:
    if depth > 8 or not isinstance(value, dict):
        return {}
    if any(key in value for key in ("content", "content_v2", "title")):
        return value
    if isinstance(value.get("post"), dict):
        return _body(value["post"], depth + 1)
    locales = [key for key in value if isinstance(key, str) and _LOCALE.fullmatch(key)]
    ordered = [key for key in ("zh_cn", "en_us") if key in locales]
    ordered.extend(key for key in locales if key not in ordered)
    candidates = []
    for key in ordered:
        candidate = _body(value[key], depth + 1)
        if candidate:
            candidates.append(candidate)
            if _nonempty(candidate):
                return candidate
    if candidates:
        return candidates[0]
    # A post consisting only of uploaded files still has meaningful resources.
    return value if isinstance(value.get("files"), list) else {}


def _fence(language: str, text: str) -> str:
    lang = re.sub(r"[^A-Za-z0-9_+#.\-]", "", language.strip())[:32]
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}{lang}\n{text}" + ("" if text.endswith("\n") else "\n") + fence


def _code(text: str) -> str:
    if "\n" in text:
        return _fence("", text)
    fence = "`"
    while fence in text:
        fence += "`"
    pad = " " if text.startswith(("`", " ")) or text.endswith(("`", " ")) else ""
    return f"{fence}{pad}{text}{pad}{fence}" if text else ""


class _Attrs(HTMLParser):
    def __init__(self, source: str):
        super().__init__(convert_charrefs=True)
        self.attrs: dict[str, str] = {}
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "at":
            self.attrs = {key.lower(): value or "" for key, value in attrs}

    handle_startendtag = handle_starttag


def _at_rule(state, silent: bool) -> bool:
    match = _AT.match(state.src, state.pos)
    if not match:
        return False
    attrs = _Attrs("<at " + match.group("attrs") + ">").attrs
    ident = attrs.get("user_id", "")
    if not ident:
        return False
    if not silent:
        token = state.push("feishu_at", "", 0)
        token.meta = {"user_id": ident, "user_name": html.unescape(match.group("label") or ""),
                      "post_span": (state.pos, match.end())}
    state.pos = match.end()
    return True


def _key_rule(state, silent: bool) -> bool:
    if state.src[state.pos] != "@":
        return False
    for entry in state.env.get("post_mentions", []):
        end = state.pos + len(entry.key)
        if (entry.key and state.src.startswith(entry.key, state.pos)
                and (end == len(state.src) or not state.src[end].isdigit())):
            if not silent:
                token = state.push("feishu_at", "", 0)
                token.meta = {"user_id": entry.key, "user_name": entry.name,
                              "post_span": (state.pos, end)}
            state.pos = end
            return True
    return False


def _image_rule(state, silent: bool) -> bool:
    start = state.pos
    matched = _image(state, silent)
    if matched and not silent:
        state.tokens[-1].meta["post_span"] = (start, state.pos)
    return matched


_MD = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
_MD.inline.ruler.before("html_inline", "feishu_at", _at_rule)
_MD.inline.ruler.before("text", "feishu_key", _key_rule)
_MD.inline.ruler.at("image", _image_rule)


@dataclass
class PostRender:
    text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    control_text: str = ""
    mention_ids: list[str] = field(default_factory=list)
    link_texts: list[str] = field(default_factory=list)


@dataclass
class _Piece:
    text: str = ""
    control: str = ""
    safe: bool = True
    substantive: bool = False


class _Renderer:
    def __init__(self, source_id: str, mentions: Any, compact_quotes: bool):
        from bridge.feishu.mentions import current_bot, mention_entries

        raw = mentions if isinstance(mentions, (list, tuple)) else []
        self.entries = []
        pending = []
        for item in raw:
            if all(hasattr(item, key) for key in ("open_id", "key", "name", "is_all")):
                self.entries.append(item)
            elif isinstance(item, dict):
                pending.append(SimpleNamespace(**item))
            else:
                pending.append(item)
        self.entries.extend(mention_entries(SimpleNamespace(mentions=pending)))
        self.bot_id = current_bot()
        self.source_id = source_id
        self.compact_quotes = compact_quotes
        self.attachments: list[Attachment] = []
        self.resources: dict[tuple[str, str, str], Attachment] = {}
        self.markers: list[tuple[str, Any, str]] = []
        self.marker_prefix = "\uf000post:" + uuid.uuid4().hex + ":"
        self.marker_pattern = re.compile(re.escape(self.marker_prefix) + r"(\d+)\uf001")
        self.mention_ids: list[str] = []
        self.links: list[str] = []
        self.nodes = 0

    def _mention(self, ident: str, name: str = "", *, quote: bool = False) -> tuple[str, str]:
        from bridge.feishu.mentions import is_self_id

        entry = next((entry for entry in self.entries if ident and ident in (entry.key, entry.open_id)), None)
        resolved = entry.open_id if entry and entry.open_id else ident
        is_all = ident in {"all", "@all", "@_all"} or bool(entry and entry.is_all)
        if is_all:
            resolved = "all"
        if resolved and not quote and resolved not in self.mention_ids:
            self.mention_ids.append(resolved)
        if is_all:
            return "@所有人", "@所有人"
        if is_self_id(resolved, self.bot_id):
            return "@你", ""
        label = (entry.name if entry and entry.name else name).strip() or "未命名"
        return f"@{label}", f"@{label}"

    def _text(self, text: str, *, quote: bool = False, links: bool = True) -> tuple[str, str]:
        # Only placeholders backed by the message's actual mention list are nodes.
        shown = control = text
        for entry in sorted(self.entries, key=lambda item: len(item.key), reverse=True):
            if not entry.key:
                continue
            pattern = re.compile(re.escape(entry.key) + r"(?!\d)")
            if not pattern.search(text):
                continue
            label, command = self._mention(entry.key, entry.name, quote=quote)
            shown = pattern.sub(lambda _: label, shown)
            control = pattern.sub(lambda _: command, control)
        if links:
            self.links.append(text)
        return shown, control

    def _marker(self, kind: str, item: Any, label: str = "") -> str:
        index = len(self.markers)
        self.markers.append((kind, item, label))
        return f"{self.marker_prefix}{index}\uf001"

    def _resolve(self, text: str) -> str:
        def replace(match):
            index = int(match.group(1))
            if index >= len(self.markers):
                return match.group(0)
            kind, item, label = self.markers[index]
            if kind == "linked_image":
                return label
            if kind == "folder":
                replacement = f"[文件夹：{(item.name if item is not None else label) or '未命名'}]"
            elif kind == "image":
                replacement = f"[图片：{label}]" if label else "[图片]"
            else:
                name = item.name if item is not None else label
                prefix = "视频" if kind == "media" or (item is not None and item.kind == "media") else "文件"
                replacement = f"[{prefix}：{name or '未命名'}]"
            return replacement
        return self.marker_pattern.sub(replace, text)

    def _supplement(self, selected: _Piece, fallback: _Piece) -> None:
        """Append only resources absent from the displayed representation."""
        def identity(kind, item, label):
            if kind == "linked_image":
                return kind, item
            return (kind, label) if item is None else ("resource", id(item))

        shown = set()
        for match in self.marker_pattern.finditer(selected.text):
            kind, item, label = self.markers[int(match.group(1))]
            shown.add(identity(kind, item, label))
        additional = []
        for match in self.marker_pattern.finditer(fallback.text):
            kind, item, label = self.markers[int(match.group(1))]
            marker = identity(kind, item, label)
            if marker not in shown:
                shown.add(marker)
                additional.append(f"{label} ({item})" if kind == "linked_image" and item not in label else match.group(0))
        if additional:
            selected.text += ("\n" if selected.text else "") + "\n".join(additional)
            selected.safe = False

    def _resource(self, element: dict, kind: str, source_id: str | None, *, label: bool = True) -> str:
        from bridge.feishu.media.parse import Attachment

        if _folder(element.get("is_folder")):
            kind = "folder"
        key = _string(element.get("image_key") if kind == "image" else element.get("file_key")).strip()
        name = _string(element.get("file_name") or element.get("name")).strip()
        alt = _string(element.get("alt") or element.get("title")).strip()
        if not key:
            return self._marker(kind, None, name or alt) if label and (name or alt) else ""
        family = "image" if kind == "image" else "folder" if kind == "folder" else "file"
        marker = (source_id or "", family, key)
        existing = self.resources.get(marker)
        if existing is None and source_id is not None:
            suffix = ".jpg" if kind == "image" else ".mp4" if kind == "media" else "" if kind == "folder" else ".bin"
            existing = Attachment(kind=kind, key=key, name=name or f"{key}{suffix}", source_message_id=source_id)
            self.resources[marker] = existing
            self.attachments.append(existing)
        elif existing is not None:
            if name:
                existing.name = name
            if kind == "media":
                existing.kind = "media"
        return self._marker(kind, existing, alt if kind == "image" else name) if label else ""

    def _styled(self, text: str, style: Any) -> tuple[str, bool]:
        styles = style if isinstance(style, list) else []
        if "code" in styles:
            return _code(text), False
        for key, opening, closing in (("bold", "**", "**"), ("italic", "*", "*"),
                                     ("underline", "<u>", "</u>"), ("lineThrough", "~~", "~~")):
            if key in styles and text:
                text = opening + text + closing
        return text, True

    def content(self, content: Any, source_id: str | None, *, quote: bool = False, depth: int = 0) -> _Piece:
        if depth > _MAX_DEPTH:
            return _Piece(safe=False)
        content = _decode(content)
        if isinstance(content, dict):
            if "tag" in content or "type" in content:
                return self.element(content, source_id, quote=quote, depth=depth + 1)
            if "content_v2" in content or "content" in content:
                return self.body(content, source_id, quote=quote, depth=depth + 1)
            return _Piece(safe=False)
        if not isinstance(content, list):
            return _Piece(safe=False)
        rows: list[_Piece] = []
        for row in content:
            elements = row if isinstance(row, list) else [row]
            pieces = [self.element(element, source_id, quote=quote, depth=depth + 1) for element in elements]
            rows.append(_Piece("".join(p.text for p in pieces), "".join(p.control for p in pieces),
                               all(p.safe for p in pieces), any(p.substantive for p in pieces)))
        return _Piece("\n".join(row.text for row in rows), "\n".join(row.control for row in rows),
                      all(row.safe for row in rows), any(row.substantive for row in rows))

    def element(self, element: Any, source_id: str | None, *, quote: bool = False, depth: int = 0) -> _Piece:
        self.nodes += 1
        if depth > _MAX_DEPTH or self.nodes > _MAX_NODES or not isinstance(element, dict):
            return _Piece(safe=False)
        tag = _string(element.get("tag") or element.get("type")).strip().lower()
        raw = element.get("text") if element.get("text") is not None else element.get("content")
        if tag == "text":
            if not isinstance(raw, str):
                return _Piece(safe=False)
            text = html.unescape(raw) if element.get("un_escape") is True else raw
            if isinstance(element.get("style"), list) and "code" in element["style"]:
                return _Piece(_code(text), safe=False, substantive=bool(text.strip()))
            shown, control = self._text(text, quote=quote)
            shown, safe = self._styled(shown, element.get("style"))
            return _Piece(shown, control, safe, bool(text.strip()))
        if tag in {"md", "markdown", "lark_md"}:
            return self.markdown(_string(raw), source_id, quote=quote)
        if tag in {"code", "code_block", "pre"}:
            text = _string(raw)
            shown = _code(text) if tag == "code" else _fence(_string(element.get("language") or element.get("lang")), text)
            return _Piece(shown, safe=False, substantive=bool(text.strip()))
        if tag in {"at", "mention"}:
            ident = _string(element.get("user_id") or element.get("open_id") or element.get("key"))
            shown, control = self._mention(ident, _string(element.get("user_name") or element.get("name")), quote=quote)
            shown, _ = self._styled(shown, element.get("style"))
            return _Piece(shown, control, bool(ident), True)
        if tag in {"a", "link"}:
            href = _string(element.get("href") or element.get("url"))
            label = _string(element.get("text") or element.get("title")) or href
            self.links.append(href)
            shown = f"[{label}]({href})" if href and label != href else label
            shown, _ = self._styled(shown, element.get("style"))
            return _Piece(shown, safe=False, substantive=bool(shown.strip()))
        if tag in {"img", "image", "file", "media", "audio", "folder"}:
            kind = "image" if tag in {"img", "image"} else tag
            shown = self._resource(element, kind, source_id)
            if tag == "media" and _string(element.get("image_key")):
                cover = dict(element)
                cover.pop("file_name", None)
                cover.pop("name", None)
                self._resource(cover, "image", source_id, label=False)
            return _Piece(shown, safe=False)
        if tag in {"quote", "blockquote", "quotation"}:
            from bridge.feishu.media.parse import Attachment, _is_message_id

            quote_id = _string(element.get("message_id") or element.get("quoted_message_id") or element.get("quote_message_id"))
            if quote_id:
                # 带消息 ID 的引用快照可能来自未授权的会话或发送者。只传递引用，
                # 原文和附件由引用链在核对真实来源后统一读取。
                if not _is_message_id(quote_id) or quote_id == self.source_id:
                    return _Piece("[引用消息]", safe=False)
                marker = (quote_id, "quote_ref", quote_id)
                if marker not in self.resources:
                    item = Attachment(kind="quote_ref", key=quote_id, name=quote_id, source_message_id=quote_id)
                    self.resources[marker] = item
                    self.attachments.append(item)
                return _Piece("[引用消息]", safe=False, substantive=True)
            snapshot = element.get("text")
            if snapshot is None:
                snapshot = element.get("content", element.get("children", []))
            if isinstance(snapshot, str):
                child = self.markdown(snapshot, None, quote=True)
            else:
                child = self.content(snapshot, None, quote=True, depth=depth + 1)
            text = child.text
            if self.compact_quotes and len(text) > 500 and _is_message_id(self.source_id):
                marker = (self.source_id, "detail", self.source_id)
                if marker not in self.resources:
                    item = Attachment(kind="detail", key=self.source_id, name="完整消息", source_message_id=self.source_id)
                    self.resources[marker] = item
                    self.attachments.append(item)
                text = self._quote_excerpt(text)
            return _Piece("\n".join("> " + line for line in text.split("\n")) if text else "[引用消息]",
                          safe=False, substantive=child.substantive)
        if tag == "emotion":
            emoji = _string(element.get("emoji_type")).strip()
            return _Piece(f"[表情 {emoji}]" if emoji else "[表情]", safe=False, substantive=True)
        if tag in {"br", "line_break"}:
            return _Piece("\n", "\n")
        if tag in {"hr", "divider"}:
            return _Piece("\n---\n", safe=False)
        children = next((element[key] for key in ("children", "elements", "content") if isinstance(element.get(key), (list, dict))), None)
        if children is not None:
            # Inline wrappers contain a row; block wrappers contain paragraphs.
            if tag in {"span", "p", "paragraph", "div", "li", "list_item", "heading", "h1", "h2", "h3", "ul", "ol", "list"}:
                is_list = tag in {"ul", "ol", "list"}
                nested = children if is_list or any(isinstance(item, list) for item in children) else [children] if isinstance(children, list) else children
                child = self.content(nested, source_id, quote=quote, depth=depth + 1)
                if is_list:
                    ordered = tag == "ol" or element.get("ordered") is True
                    lines = child.text.split("\n")
                    child.text = "\n".join((f"{i + 1}. " if ordered else "- ") + line for i, line in enumerate(lines))
                    child.safe = False
                elif tag in {"heading", "h1", "h2", "h3"}:
                    level = int(tag[1]) if tag.startswith("h") and len(tag) == 2 else 1
                    child.text = "#" * level + " " + child.text
                    child.safe = False
                return child
            child = self.content(children, source_id, quote=quote, depth=depth + 1)
            child.safe = False
            return child
        # Unknown tags can carry readable text, but cannot authorize commands.
        if isinstance(raw, str):
            shown, _ = self._text(raw, quote=quote)
            return _Piece(shown, safe=False, substantive=bool(raw.strip()))
        return _Piece(safe=False)

    @staticmethod
    def _quote_excerpt(text: str, limit: int = 500) -> str:
        """Cut only between complete top-level Markdown blocks, never through code."""
        lines = text.splitlines(keepends=True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        depth = 0
        end = 0
        for token in _MD.parse(text):
            if token.nesting < 0:
                depth -= 1
            if depth == 0 and token.map and offsets[token.map[1]] <= limit:
                end = offsets[token.map[1]]
            if token.nesting > 0:
                depth += 1
        note = "[引用节选，完整原文见引用消息]"
        return text[:end].rstrip("\r\n") + "\n\n" + note if end else note

    @staticmethod
    def _inline_positions(inline, lines: list[str], offsets: list[int], cursors: dict[int, int]) -> list[int | None]:
        """Map parser content back to authored lines, retaining all surrounding syntax.

        Block parsing strips quote/list prefixes and table cells. Only replacement
        spans need positions; a line that cannot be mapped is kept verbatim.
        """
        positions: list[int | None] = []
        if not inline.map:
            return [None] * len(inline.content)
        for index, content_line in enumerate(inline.content.splitlines(keepends=True)):
            line_no = inline.map[0] + index
            if line_no >= len(lines) or line_no >= inline.map[1]:
                positions.extend([None] * len(content_line))
                continue
            raw = lines[line_no].rstrip("\r\n")
            fragment = content_line.rstrip("\r\n")
            trim = len(fragment) - len(fragment.lstrip())
            needle = fragment[trim:]
            lower = cursors.get(line_no, 0)
            found = raw.find(needle, lower) if needle else -1
            mapped = list(range(len(raw)))
            if found < 0 and needle:
                # GFM table cell parsing removes the slash from escaped pipes.
                chars, mapped = [], []
                for col, char in enumerate(raw):
                    if char == "\\" and col + 1 < len(raw) and raw[col + 1] == "|":
                        continue
                    chars.append("\ufffd" if char == "\x00" else char)
                    mapped.append(col)
                normalized = "".join(chars)
                start = next((i for i, col in enumerate(mapped) if col >= lower), len(mapped))
                found = normalized.find(needle, start)
            if found < 0:
                positions.extend([None] * len(fragment))
            else:
                positions.extend([None] * trim)
                positions.extend(offsets[line_no] + mapped[found + i] for i in range(len(needle)))
                if needle:
                    cursors[line_no] = mapped[found + len(needle) - 1] + 1
            if content_line.endswith("\n"):
                positions.append(offsets[line_no] + len(lines[line_no]) - 1)
        return positions

    def markdown(self, text: str, source_id: str | None, *, quote: bool = False) -> _Piece:
        # Retain authored Markdown and replace only semantic Feishu nodes. This
        # preserves references, titles, indentation, tables, escapes and fences.
        env = {"post_mentions": sorted(self.entries, key=lambda item: len(item.key), reverse=True)}
        tokens = _MD.parse(text, env)
        lines = text.splitlines(keepends=True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        replacements: list[tuple[int, int, str]] = []
        cursors: dict[int, int] = {}
        quote_depth = 0
        useful = False
        for block in tokens:
            if block.type == "blockquote_open":
                quote_depth += 1
            elif block.type == "blockquote_close":
                quote_depth = max(0, quote_depth - 1)
            if block.type in {"fence", "code_block", "html_block"}:
                useful |= bool(block.content.strip())
            children = block.children or []
            if block.type == "html_block" and _AT.fullmatch(block.content.strip()):
                children = []
                _MD.inline.parse(block.content, _MD, env, children)
            elif block.type != "inline":
                continue
            positions = self._inline_positions(block, lines, offsets, cursors)
            quoted = quote or quote_depth > 0
            owner = source_id
            if quote_depth and not (quote and source_id and source_id != self.source_id):
                owner = None
            link_depth = 0
            for token in children:
                kind = token.type
                if kind == "link_open":
                    self.links.append(token.attrGet("href") or "")
                    link_depth += 1
                elif kind == "link_close":
                    link_depth = max(0, link_depth - 1)
                elif kind == "text":
                    if not link_depth:
                        self.links.append(token.content)
                    useful |= bool(token.content.strip())
                elif kind in {"code_inline", "html_inline"}:
                    useful |= bool(token.content.strip())
                if kind not in {"image", "feishu_at"}:
                    continue
                span = token.meta.get("post_span")
                if not span or span[0] >= len(positions) or span[1] > len(positions) or span[0] == span[1]:
                    continue
                start, last = positions[span[0]], positions[span[1] - 1]
                if start is None or last is None:
                    continue
                if kind == "feishu_at":
                    shown, _ = self._mention(token.meta["user_id"], token.meta["user_name"], quote=quoted)
                    useful = True
                else:
                    target = token.attrGet("src") or ""
                    if _IMAGE_KEY.fullmatch(target):
                        shown = self._resource({"image_key": target, "alt": token.content}, "image", owner)
                    else:
                        shown = self._marker("linked_image", target, text[start:last + 1])
                replacements.append((start, last + 1, shown))
        output, cursor = [], 0
        for start, end, shown in sorted(replacements):
            if start < cursor:
                continue
            output.extend((text[cursor:start], shown))
            cursor = end
        output.append(text[cursor:])
        return _Piece("".join(output), safe=False, substantive=useful)

    def _files(self, records: Any, source_id: str | None) -> list[str]:
        if not isinstance(records, list):
            return []
        labels = []
        for record in records:
            if not isinstance(record, dict):
                continue
            key = _string(record.get("file_key")).strip()
            if not key and not _folder(record.get("is_folder")):
                continue
            marker = (source_id or "", "folder" if _folder(record.get("is_folder")) else "file", key)
            seen = marker in self.resources
            text = self._resource(record, "file", source_id, label=not seen)
            if text:
                labels.append(text)
        return labels

    def body(self, body: dict[str, Any], source_id: str | None, *, quote: bool = False, depth: int = 0) -> _Piece:
        # Probe each representation separately: legacy text must never be repeated.
        legacy = body.get("content")
        modern = body.get("content_v2")
        if modern is not None:
            modern_piece = self.content(modern, source_id, quote=quote, depth=depth + 1)
            if modern_piece.substantive:
                selected = modern_piece
                if legacy is not None:
                    # A resource-only pass does not contribute stale text/mentions/links.
                    mentions, links = list(self.mention_ids), list(self.links)
                    fallback = self.content(legacy, source_id, quote=True, depth=depth + 1)
                    self.mention_ids, self.links = mentions, links
                    self._supplement(selected, fallback)
            else:
                selected = self.content(legacy, source_id, quote=quote, depth=depth + 1) if legacy is not None else modern_piece
                # Keep resource locations supplied by v2 without repeating its body.
                if legacy is not None:
                    if not selected.text.strip():
                        selected = modern_piece
                    else:
                        self._supplement(selected, modern_piece)
        else:
            selected = self.content(legacy if legacy is not None else [], source_id, quote=quote, depth=depth + 1)
        labels = self._files(body.get("files"), source_id)
        if labels:
            selected.text += ("\n" if selected.text else "") + "\n".join(labels)
        if isinstance(body.get("files"), list) and body["files"]:
            selected.safe = False
        title = _string(body.get("title"))
        if title:
            shown, _ = self._text(title, quote=quote)
            selected.text = shown + ("\n" + selected.text if selected.text else "")
            selected.safe = False
            selected.substantive = True
        elif body.get("title") is not None and not isinstance(body.get("title"), str):
            selected.safe = False
        return selected


def render_post(content_obj: Any, source_message_id: str = "", mentions: Any = None, *, compact_quotes: bool = False) -> PostRender:
    renderer = _Renderer(source_message_id, mentions, compact_quotes)
    body = _body(content_obj)
    if not body:
        return PostRender()
    piece = renderer.body(body, source_message_id)
    # Files can sit outside a selected locale or the custom-bot post wrapper.
    sources = [content_obj]
    if isinstance(content_obj, dict) and isinstance(content_obj.get("post"), dict):
        sources.append(content_obj["post"])
    for source in sources:
        if source is body or not isinstance(source, dict):
            continue
        labels = renderer._files(source.get("files"), source_message_id)
        if labels:
            piece.text += ("\n" if piece.text else "") + "\n".join(labels)
        if isinstance(source.get("files"), list) and source["files"]:
            piece.safe = False
    return PostRender(renderer._resolve(piece.text), renderer.attachments,
                      piece.control if piece.safe else "", renderer.mention_ids, renderer.links)
