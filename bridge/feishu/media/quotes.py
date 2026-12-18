from __future__ import annotations

import re
from typing import Any, Callable

from bridge.feishu.media.parse import (
    QuotedTurn,
    _interactive_text,
    _is_message_id,
    _is_thread_id,
    _parse_content,
    _parse_typed_content,
)

# 飞书对展开不了的卡片、帖子给出的占位，不是群里的正文。
UPGRADE_NOTICE = "请升级至最新版本客户端，以查看内容"
USER_CARD_CONTENT = "user_card_content"
CARD_UNREADABLE = "飞书卡片，正文未能展开"
_EMPTY_AT_RE = re.compile(
    r"""<at\b[^>]*\buser_id\s*=\s*(["'])\s*\1[^>]*>(?:\s*</at>)?""",
    re.IGNORECASE,
)

MAX_QUOTE_CHAIN = 30
MAX_THREAD_MESSAGES = 50
MessageFilter = Callable[[Any], bool]


def fetch_quoted_context(
    lark_client: Any,
    data: Any,
    log: Callable[[str], None] | None = None,
    *,
    include_history: bool = True,
    known_ids: set[str] | None = None,
    allow_message: MessageFilter | None = None,
) -> tuple[list[QuotedTurn], dict, dict[str, list[str]]]:
    """事件体只有引用/回复 ID，不含别人原文。新对话才拉当前这句所在的整段话题；续聊沿这条消息的引用链向上拉，不重放话题里的其它消息。

    被引用的消息只拉它自己和它的引用链，它所在的别的话题不整段拉进来。
    known_ids 只在续聊时生效。已经交给当前 Agent 的编号不再请求。新对话整段拉取不看这张表。
    """
    emit = log or (lambda _msg: None)
    message = getattr(getattr(data, "event", None), "message", None)
    if message is None or lark_client is None:
        return [], {}, {}

    current_id = str(getattr(message, "message_id", "") or "")
    if not include_history:
        turns, cursor, links = _fetch_immediate_quotes(
            lark_client,
            data,
            current_id,
            emit,
            known_ids=known_ids,
            allow_message=allow_message,
        )
        return turns, cursor, links

    seed_ids, thread_ids = _seed_refs(data)
    if not seed_ids and not thread_ids:
        return [], {}, {}

    emit(
        "引用线索 "
        + f"parent_id={getattr(message, 'parent_id', None) or '-'} "
        + f"root_id={getattr(message, 'root_id', None) or '-'} "
        + f"thread_id={getattr(message, 'thread_id', None) or '-'} "
        + f"seeds={len(seed_ids)} threads={len(thread_ids)}"
    )

    by_id: dict[str, QuotedTurn] = {}
    links: dict[str, list[str]] = {}
    pending = list(seed_ids)
    seen: set[str] = {current_id} if current_id else set()

    def track(turn: QuotedTurn, next_ids: list[str]) -> None:
        mid = turn.message_id
        if not mid:
            return
        bucket = links.setdefault(mid, [])
        for item in next_ids:
            if item and item != mid and item not in bucket:
                bucket.append(item)

    while pending and len(by_id) < MAX_QUOTE_CHAIN:
        mid = pending.pop(0)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        fetched = _get_quote_messages(lark_client, mid, emit, allow_message=allow_message)
        if not fetched:
            continue
        for item in fetched:
            turn, next_ids, thread_id = item
            track(turn, next_ids)
            if turn.message_id == current_id:
                pending.extend(next_ids)
                if thread_id and thread_id not in thread_ids:
                    thread_ids.append(thread_id)
                continue
            if turn.message_id not in by_id:
                by_id[turn.message_id] = turn
            for next_id in next_ids:
                if next_id not in seen and next_id != current_id:
                    pending.append(next_id)

    leftover_threads: list[dict[str, str]] = []
    for thread_id in thread_ids:
        if len(by_id) >= MAX_QUOTE_CHAIN:
            leftover_threads.append({"id": thread_id, "token": ""})
            continue
        room = MAX_QUOTE_CHAIN - len(by_id)
        listed, next_token = _list_thread(lark_client, thread_id, emit, limit=room, allow_message=allow_message)
        for turn, next_ids, _nested in listed:
            track(turn, next_ids)
            if turn.message_id == current_id or turn.message_id in by_id:
                continue
            if len(by_id) >= MAX_QUOTE_CHAIN:
                break
            by_id[turn.message_id] = turn
            for next_id in next_ids:
                if next_id not in seen and next_id != current_id:
                    pending.append(next_id)
        if next_token and not any(item.get("id") == thread_id for item in leftover_threads):
            leftover_threads.append({"id": thread_id, "token": next_token})

    if pending and len(by_id) < MAX_QUOTE_CHAIN:
        while pending and len(by_id) < MAX_QUOTE_CHAIN:
            mid = pending.pop(0)
            if not mid or mid in seen:
                continue
            seen.add(mid)
            for turn, next_ids, _thread in _get_quote_messages(lark_client, mid, emit, allow_message=allow_message):
                track(turn, next_ids)
                if turn.message_id == current_id or turn.message_id in by_id:
                    continue
                by_id[turn.message_id] = turn
                for next_id in next_ids:
                    if next_id not in seen:
                        pending.append(next_id)

    turns = list(by_id.values())
    turns.sort(key=lambda item: (item.create_time, item.message_id))
    leftover_ids: list[str] = []
    for mid in pending:
        if mid and mid not in seen and mid not in by_id and mid not in leftover_ids:
            leftover_ids.append(mid)
    cursor: dict[str, Any] = {}
    if leftover_ids:
        cursor["ids"] = leftover_ids
    if leftover_threads:
        cursor["threads"] = leftover_threads
    if not turns:
        emit("引用链拉取为空，请确认应用有获取单条消息 / 会话历史消息权限")
    else:
        emit(f"已拉取引用/回复对话链 {len(turns)} 条")
    return turns, cursor, links


def quote_seed_ids(data: Any, current_id: str = "") -> list[str]:
    """当前消息带出来的引用、父消息和话题根。当前这句自己不算。"""
    message = getattr(getattr(data, "event", None), "message", None)
    raw = getattr(data, "_raw_event", None)
    if not isinstance(raw, dict):
        raw = {}
    raw_event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    raw_message = raw_event.get("message") if isinstance(raw_event.get("message"), dict) else {}
    ids = _collect_ids(
        [
            getattr(message, "quote", None),
            getattr(getattr(data, "event", None), "quote", None),
            raw_event.get("quote"),
            raw_message.get("quote"),
            raw_message.get("quoted_message_id"),
            raw_message.get("quote_message_id"),
            getattr(message, "parent_id", None),
            raw_message.get("parent_id"),
            getattr(message, "root_id", None),
            raw_message.get("root_id"),
        ],
        _is_message_id,
    )
    if getattr(message, "message_type", "") == "post":
        post = _parse_typed_content("post", _parse_content(message.content or "{}"), current_id, strict=False,
                                    mentions=getattr(message, "mentions", None))
        ids.extend(item.key for item in post.attachments if item.kind == "quote_ref")
    return list(dict.fromkeys(mid for mid in ids if mid and mid != current_id))


def fetch_message_page(
    lark_client: Any,
    message_ids: list[str],
    emit: Callable[[str], None] | None = None,
    *,
    check=None,
    allow_message: MessageFilter | None = None,
    rejected_ids: set[str] | None = None,
) -> tuple[list[QuotedTurn], dict[str, list[str]]]:
    """按编号取一页正文，并带回每条消息上的后续链接。"""
    emit = emit or (lambda _msg: None)
    found: dict[str, QuotedTurn] = {}
    links: dict[str, list[str]] = {}
    for mid in message_ids:
        if not mid or mid in found:
            continue
        if check:
            check()
        for turn, next_ids, _thread in _get_quote_messages(
            lark_client, mid, emit, allow_message=allow_message, rejected_ids=rejected_ids
        ):
            if not turn.message_id or turn.message_id in found:
                continue
            found[turn.message_id] = turn
            bucket: list[str] = []
            for item in next_ids:
                if item and item != turn.message_id and item not in bucket:
                    bucket.append(item)
            links[turn.message_id] = bucket
    turns = list(found.values())
    turns.sort(key=lambda item: (item.create_time, item.message_id))
    return turns, links


def resolve_quote_cursor(new_cursor: dict | None, previous: dict | None, *, continuing: bool) -> dict:
    """这一轮有新的未读完游标就用新的。续聊没有新消息时，保留上一轮还没读完的后半段。"""
    if new_cursor:
        return new_cursor
    if continuing and previous:
        return previous
    return {}


# 进度卡片的副标题。正文已经说明了结果，这两个词不带信息；「已停止」「处理失败」留着，模型要知道那一轮没做完。
CARD_STATUS_NOISE = {"已完成", "处理中"}


def prepare_quoted_turns(
    turns: list[QuotedTurn],
    bot_name: str = "",
) -> tuple[list[QuotedTurn], list[str]]:
    """去掉卡片标题、卡片上「已完成」这类状态字、升级占位和空 at。两条正文相同的真人消息都保留。返回丢掉的消息编号。"""
    title = (bot_name or "").strip()
    kept: list[QuotedTurn] = []
    dropped: list[str] = []
    for turn in turns:
        if turn.message_type and turn.message_type != "interactive":
            # These are visible user contents. Line cleanup would corrupt code,
            # quoted text and deliberate blank lines in rich posts.
            if turn.text or turn.attachments:
                kept.append(turn)
            elif turn.message_id and turn.message_id not in dropped:
                dropped.append(turn.message_id)
            continue
        cleaned = _EMPTY_AT_RE.sub("", turn.text or "")
        lines: list[str] = []
        for line in cleaned.splitlines():
            stripped = line.strip()
            if not stripped or stripped == UPGRADE_NOTICE or (title and stripped == title):
                continue
            # 只对卡片消息去。真人打的「已完成」是正文，不能丢。
            if turn.message_type == "interactive" and stripped in CARD_STATUS_NOISE:
                continue
            lines.append(line.rstrip())
        text = "\n".join(lines).strip()
        if not text and not turn.attachments:
            if turn.message_id and turn.message_id not in dropped:
                dropped.append(turn.message_id)
            continue
        if not text:
            text = CARD_UNREADABLE
        turn.text = text
        kept.append(turn)
    return kept, dropped


def _fetch_immediate_quotes(
    lark_client: Any,
    data: Any,
    current_id: str,
    emit: Callable[[str], None],
    *,
    known_ids: set[str] | None = None,
    allow_message: MessageFilter | None = None,
) -> tuple[list[QuotedTurn], dict, dict[str, list[str]]]:
    """续聊不重放整段话题。这条消息引用了谁，就顺着那条的 parent / quote 继续向上拉。

    已经交给当前 Agent 的编号不请求。当前这条消息自己的 root_id 如果还没交过，仍然要拉。
    """
    message = getattr(getattr(data, "event", None), "message", None)
    raw = getattr(data, "_raw_event", None)
    if not isinstance(raw, dict):
        raw = {}
    raw_event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    raw_message = raw_event.get("message") if isinstance(raw_event.get("message"), dict) else {}
    known = {str(item) for item in (known_ids or set()) if item}
    ids = quote_seed_ids(data, current_id)
    ids = [mid for mid in ids if mid != current_id and mid not in known]
    parent = str(getattr(message, "parent_id", None) or raw_message.get("parent_id") or "")
    if _is_message_id(parent) and parent != current_id and parent not in known and parent not in ids:
        ids.append(parent)
    root = str(getattr(message, "root_id", None) or raw_message.get("root_id") or "")
    if _is_message_id(root) and root != current_id and root not in known and root not in ids:
        ids.append(root)
    if not ids:
        return [], {}, {}
    found: dict[str, QuotedTurn] = {}
    links: dict[str, list[str]] = {}
    pending = list(ids)
    seen: set[str] = set(known)
    if current_id:
        seen.add(current_id)
    while pending and len(found) < MAX_QUOTE_CHAIN:
        mid = pending.pop(0)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        for turn, next_ids, _thread in _get_quote_messages(lark_client, mid, emit, allow_message=allow_message):
            if not turn.message_id or turn.message_id == current_id or turn.message_id in known:
                continue
            if turn.message_id not in found:
                found[turn.message_id] = turn
            bucket = links.setdefault(turn.message_id, [])
            for next_id in next_ids:
                if next_id and next_id != turn.message_id and next_id not in bucket:
                    bucket.append(next_id)
            for next_id in next_ids:
                if next_id not in seen and next_id != current_id and next_id not in pending:
                    pending.append(next_id)
            if len(found) >= MAX_QUOTE_CHAIN:
                break
    turns = list(found.values())
    turns.sort(key=lambda item: (item.create_time, item.message_id))
    leftover_ids = [
        mid for mid in pending if mid and mid not in seen and mid not in found
    ]
    cursor = {"ids": leftover_ids} if leftover_ids else {}
    if turns:
        emit(f"已拉取引用链 {len(turns)} 条")
    return turns, cursor, links


def continue_quote_chain(
    lark_client: Any,
    cursor: dict | None,
    emit: Callable[[str], None] | None = None,
    *,
    check=None,
    allow_message: MessageFilter | None = None,
) -> tuple[list[QuotedTurn], dict]:
    """从上次没展开的引用继续，每次最多 30 条。"""
    emit = emit or (lambda _msg: None)
    cursor = cursor or {}
    pending = [str(mid) for mid in (cursor.get("ids") or []) if mid]
    threads = [dict(item) for item in (cursor.get("threads") or []) if isinstance(item, dict) and item.get("id")]
    by_id: dict[str, QuotedTurn] = {}
    seen: set[str] = set()

    def pull_ids() -> None:
        while pending and len(by_id) < MAX_QUOTE_CHAIN:
            mid = pending.pop(0)
            if not mid or mid in seen:
                continue
            seen.add(mid)
            if check:
                check()
            try:
                messages = _get_quote_messages(lark_client, mid, emit, strict=True, allow_message=allow_message)
            except ValueError:
                # A removed parent cannot be reopened. Continue with its siblings.
                continue
            for turn, next_ids, _thread in messages:
                if not turn.message_id or turn.message_id in by_id:
                    continue
                by_id[turn.message_id] = turn
                for next_id in next_ids:
                    if next_id not in seen and next_id not in pending:
                        pending.append(next_id)
                if len(by_id) >= MAX_QUOTE_CHAIN:
                    break

    pull_ids()
    leftover_threads: list[dict[str, str]] = []
    for job in threads:
        if len(by_id) >= MAX_QUOTE_CHAIN:
            leftover_threads.append(job)
            continue
        room = MAX_QUOTE_CHAIN - len(by_id)
        listed, next_token = _list_thread(
            lark_client,
            str(job.get("id") or ""),
            emit,
            limit=room,
            page_token=str(job.get("token") or ""),
            strict=True, check=check,
            allow_message=allow_message,
        )
        for turn, next_ids, _nested in listed:
            if turn.message_id and turn.message_id not in by_id:
                by_id[turn.message_id] = turn
            for next_id in next_ids:
                if next_id not in seen and next_id not in pending:
                    pending.append(next_id)
        if next_token:
            leftover_threads.append({"id": str(job.get("id") or ""), "token": next_token})
    pull_ids()
    turns = list(by_id.values())
    turns.sort(key=lambda item: (item.create_time, item.message_id))
    leftover_ids = [mid for mid in pending if mid and mid not in seen and mid not in by_id]
    nxt: dict[str, Any] = {}
    if leftover_ids:
        nxt["ids"] = leftover_ids
    if leftover_threads:
        nxt["threads"] = leftover_threads
    return turns, nxt


def _seed_refs(data: Any) -> tuple[list[str], list[str]]:
    event = getattr(data, "event", None)
    message = getattr(event, "message", None)
    raw = getattr(data, "_raw_event", None)
    if not isinstance(raw, dict):
        raw = {}
    raw_event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    raw_message = raw_event.get("message") if isinstance(raw_event.get("message"), dict) else {}

    current_id = str(getattr(message, "message_id", "") or "")
    message_ids = quote_seed_ids(data, current_id)

    thread_ids = _collect_ids(
        [
            getattr(message, "thread_id", None),
            raw_message.get("thread_id"),
            raw_event.get("thread_id"),
        ],
        _is_thread_id,
    )
    return message_ids, thread_ids


def _collect_ids(values: list[Any], ok: Callable[[str], bool]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            if ok(value) and value not in seen:
                seen.add(value)
                found.append(value)
            return
        if isinstance(value, dict):
            # Only reference fields are trusted. Text, code, URLs and arbitrary
            # metadata may happen to contain a string beginning with om_.
            for key in ("message_id", "quoted_message_id", "quote_message_id", "parent_id", "root_id", "thread_id", "quote"):
                if key in value:
                    walk(value[key])
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                walk(item)
        elif value is not None:
            for key in ("message_id", "quoted_message_id", "quote_message_id", "parent_id", "root_id", "thread_id", "quote"):
                item = getattr(value, key, None)
                if item is not None:
                    walk(item)

    for value in values:
        walk(value)
    return found


def _sender_name(message: Any) -> str:
    sender = getattr(message, "sender", None)
    if sender is None:
        return "未知发送者"
    name = str(getattr(sender, "sender_name", "") or "").strip()
    if name:
        return name
    sender_type = str(getattr(sender, "sender_type", "") or "")
    if sender_type in {"app", "bot"}:
        return "机器人"
    sender_id = str(getattr(sender, "id", "") or "").strip()
    return sender_id or sender_type or "未知发送者"


def _to_quoted(message: Any) -> tuple[QuotedTurn, list[str], str]:
    mid = str(getattr(message, "message_id", "") or "")
    msg_type = str(getattr(message, "msg_type", None) or getattr(message, "message_type", None) or "text")
    body = getattr(message, "body", None)
    raw = ""
    if body is not None:
        raw = str(getattr(body, "content", "") or "")
    elif getattr(message, "content", None):
        raw = str(message.content)
    content_obj = _parse_content(raw)
    parsed = _parse_typed_content(msg_type, content_obj, mid, strict=False,
                                 mentions=getattr(message, "mentions", None))
    if getattr(message, "deleted", False) and not parsed.text:
        parsed.text = "[该消息已撤回]"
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
    remember_mentions(entries, bot_open_id)
    if msg_type != "post":
        parsed.text = apply_mention_keys(parsed.text, entries, bot_open_id)
        # apply_mention_keys 留下自己的占位。这里写成「@你」。
        parsed.text = apply_self_as_you(parsed.text, entries, bot_open_id)
    mention_names = names_line(entries, bot_open_id)
    create_raw = getattr(message, "create_time", None) or 0
    try:
        create_time = int(create_raw)
    except (TypeError, ValueError):
        create_time = 0
    next_ids = _collect_ids(
        [
            getattr(message, "parent_id", None),
            getattr(message, "root_id", None),
            getattr(message, "quote", None),
            getattr(message, "quoted_message_id", None),
            getattr(message, "quote_message_id", None),
            [item.key for item in parsed.attachments if item.kind == "quote_ref"],
        ],
        _is_message_id,
    )
    next_ids = [item for item in next_ids if item != mid]
    thread_id = str(getattr(message, "thread_id", "") or "")
    if not _is_thread_id(thread_id):
        thread_id = ""
    turn = QuotedTurn(
        message_id=mid,
        sender=_sender_name(message),
        text=parsed.text,
        attachments=[item for item in parsed.attachments if item.kind != "quote_ref"],
        create_time=create_time,
        message_type=msg_type,
        mention_names=mention_names,
        upper_message_id=str(getattr(message, "upper_message_id", "") or ""),
    )
    return turn, next_ids, thread_id


def request_original_card(builder: Any) -> Any:
    """读取交互卡片时要发送时的原始 JSON。不影响文本、图片等其他消息。"""
    return builder.card_msg_content_type(USER_CARD_CONTENT)


def _message_get_request(message_id: str) -> Any:
    from lark_oapi.api.im.v1 import GetMessageRequest

    return request_original_card(
        GetMessageRequest.builder()
        .message_id(message_id)
        .user_id_type("open_id")
        .with_sender_name(True)
    ).build()


def _raw_item_content(item: Any) -> str:
    body = getattr(item, "body", None)
    if body is not None and getattr(body, "content", None):
        return str(body.content)
    if getattr(item, "content", None):
        return str(item.content)
    return ""


def _interactive_plain(raw: str) -> str:
    return _interactive_text(_parse_content(raw or "{}")).strip()


def _interactive_needs_original(text: str) -> bool:
    if not text or text == "[飞书卡片]":
        return True
    return UPGRADE_NOTICE in text


def _interactive_has_body(text: str) -> bool:
    return any(
        stripped and stripped != UPGRADE_NOTICE
        for stripped in (line.strip() for line in text.splitlines())
    )


def _fetch_raw_content(
    lark_client: Any,
    message_id: str,
    emit: Callable[[str], None],
    *,
    allow_message: MessageFilter | None = None,
) -> str:
    items = _message_items(lark_client, message_id, emit, allow_message=allow_message)
    return _raw_item_content(items[0]) if items else ""


def fill_interactive_content(
    lark_client: Any,
    message: Any,
    emit: Callable[[str], None] | None = None,
    *,
    allow_message: MessageFilter | None = None,
) -> None:
    """事件里的交互卡片只剩升级占位时，用获取消息接口换上原始 JSON。"""
    log = emit or (lambda _msg: None)
    if lark_client is None or message is None:
        return
    if str(getattr(message, "message_type", "") or "") != "interactive":
        return
    current = _interactive_plain(str(getattr(message, "content", "") or ""))
    if not _interactive_needs_original(current):
        return
    message_id = str(getattr(message, "message_id", "") or "")
    if not message_id:
        log("交互卡片未换上 message_id=")
        return
    fetched = _fetch_raw_content(lark_client, message_id, log, allow_message=allow_message)
    if not _interactive_has_body(_interactive_plain(fetched)):
        log(f"交互卡片未换上 message_id={message_id}")
        return
    message.content = fetched
    log(f"交互卡片已换上 message_id={message_id}")


def _message_items(
    lark_client: Any,
    message_id: str,
    emit: Callable[[str], None],
    *,
    strict: bool = False,
    allow_message: MessageFilter | None = None,
    rejected_ids: set[str] | None = None,
    include_forwarded: bool = False,
) -> list[Any]:
    """先检查当前会话和发送者，再解析正文或保存提及信息。仅显式展开合并转发时保留子消息。"""
    request = _message_get_request(message_id)
    try:
        response = lark_client.im.v1.message.get(request)
    except Exception as exc:
        if strict:
            raise RuntimeError(f"读取飞书消息失败：{exc}") from exc
        emit(f"拉取引用消息失败 {message_id}: {exc}")
        return []
    if not response.success() or response.data is None:
        if strict:
            raise RuntimeError(f"飞书消息读取失败 code={response.code} msg={response.msg}")
        emit(
            f"拉取引用消息失败 {message_id} "
            f"code={getattr(response, 'code', '')} msg={getattr(response, 'msg', '')}"
        )
        return []
    items = getattr(response.data, "items", None) or []
    host = next((item for item in items if getattr(item, "message_id", None) == message_id), None)
    if host is None or getattr(host, "deleted", False) or (allow_message is not None and not allow_message(host)):
        if rejected_ids is not None:
            rejected_ids.add(message_id)
        if strict:
            raise ValueError("原消息为空、已撤回或不可用。")
        return []
    if include_forwarded and getattr(host, "msg_type", "") == "merge_forward":
        return [item for item in items if getattr(item, "message_id", None) and not getattr(item, "deleted", False)]
    return [host]


def _get_quote_messages(
    lark_client: Any,
    message_id: str,
    emit: Callable[[str], None],
    *,
    strict: bool = False,
    allow_message: MessageFilter | None = None,
    rejected_ids: set[str] | None = None,
):
    items = _message_items(lark_client, message_id, emit, strict=strict,
                           allow_message=allow_message, rejected_ids=rejected_ids)
    return [_to_quoted(item) for item in items]


def _list_thread(
    lark_client: Any,
    thread_id: str,
    emit: Callable[[str], None],
    *,
    limit: int = MAX_THREAD_MESSAGES,
    page_token: str = "",
    strict: bool = False,
    check=None,
    allow_message: MessageFilter | None = None,
) -> tuple[list[tuple[QuotedTurn, list[str], str]], str]:
    from lark_oapi.api.im.v1 import ListMessageRequest

    results: list[tuple[QuotedTurn, list[str], str]] = []
    next_token = ""
    room = max(0, limit)
    seen_pages: set[str] = set()
    while room and page_token not in seen_pages:
        seen_pages.add(page_token)
        builder = request_original_card(
            ListMessageRequest.builder()
            .container_id_type("thread")
            .container_id(thread_id)
            .page_size(min(50, room))
            .sort_type("ByCreateTimeAsc")
            .with_sender_name(True)
        )
        if page_token:
            builder = builder.page_token(page_token)
        if check:
            check()
        try:
            response = lark_client.im.v1.message.list(builder.build())
        except Exception as exc:
            if strict:
                raise RuntimeError(f"话题读取失败：{exc}") from exc
            emit(f"拉取话题消息失败 {thread_id}: {exc}")
            break
        if not response.success() or response.data is None:
            if strict:
                raise RuntimeError(f"话题读取失败 code={response.code} msg={response.msg}")
            emit(
                f"拉取话题消息失败 {thread_id} "
                f"code={getattr(response, 'code', '')} msg={getattr(response, 'msg', '')}"
            )
            break
        items = getattr(response.data, "items", None) or []
        # 按检查过的消息计数，避免因为整页被过滤而连续扫完整个话题。
        for item in items[:room]:
            if getattr(item, "message_id", None) and (allow_message is None or allow_message(item)):
                results.append(_to_quoted(item))
        room = max(0, room - len(items))
        if not getattr(response.data, "has_more", False):
            next_token = ""
            break
        page_token = str(getattr(response.data, "page_token", "") or "")
        next_token = page_token
        if not page_token or page_token in seen_pages:
            next_token = ""
            break
        if not items:
            break
    return results, next_token
