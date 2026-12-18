from __future__ import annotations

import json
import re
from typing import Any

from bridge.feishu.reply_links import feishu_text

REPLY_CHUNK = 6000


_reply_title = ""


def set_reply_card_title(name: str) -> None:
    """飞书回复卡片的标题。只从 config.json 的 bot_name 写入，代码里没有缺省名字。"""
    global _reply_title
    _reply_title = (name or "").strip()[:40]


def reply_card_title() -> str:
    return _reply_title


_FENCE_CLOSE = "\n```"
_TABLE_RULE_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")


def _open_fence(text: str) -> str:
    """返回没有闭合的代码块开头那一行（例如 ```python），全部闭合则返回空串。"""
    opening = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("```"):
            continue
        opening = "" if opening else stripped
    return opening


def _open_table_head(piece: str, rest: str) -> str:
    """切点落在表格中间时，返回这张表的表头和分隔行，给下一段重新带上。"""
    lines = piece.splitlines()
    following = rest.lstrip("\n").split("\n", 1)[0]
    if not lines or "|" not in lines[-1] or "|" not in following:
        return ""
    for index in range(len(lines) - 1, 0, -1):
        line = lines[index]
        if "|" not in line:
            return ""
        if _TABLE_RULE_RE.match(line) and "|" in lines[index - 1]:
            # 切点正好落在分隔行后面时也要带：不带的话下一段只有数据行，不再是表格。
            return lines[index - 1] + "\n" + line
    return ""


def _best_cut(rest: str, budget: int) -> int:
    for sep in ("\n\n", "\n"):
        cut = rest.rfind(sep, 0, budget)
        if cut >= budget // 2:
            return cut
    return budget


def split_text(text: str, limit: int = REPLY_CHUNK) -> list[str]:
    """优先按空行分段，其次按换行。

    切点落在代码块中间时，本段补上闭合，下一段重新打开；落在表格中间时，下一段重新带上表头。
    """
    body = text or ""
    if len(body) <= limit:
        return [body] if body else []
    chunks: list[str] = []
    rest = body
    reopen = ""
    while rest:
        if len(reopen) + len(rest) <= limit:
            chunks.append(reopen + rest)
            break
        budget = max(limit - len(reopen) - len(_FENCE_CLOSE), limit // 2)
        cut = _best_cut(rest, budget)
        piece = reopen + rest[:cut].rstrip()
        rest = rest[cut:].lstrip("\n")
        fence = _open_fence(piece)
        if fence:
            piece += _FENCE_CLOSE
            reopen = fence + "\n"
        else:
            head = _open_table_head(piece, rest)
            reopen = head + "\n" if head and len(head) < limit // 4 else ""
            if reopen and piece.endswith(head):
                # 这一段末尾只剩表头和分隔行，没有数据行。整个挪到下一段，不留一张空表。
                piece = piece[: -len(head)].rstrip()
        if piece.strip():
            chunks.append(piece)
    return chunks


def has_markdown_table(text: str) -> bool:
    lines = (text or "").splitlines()
    for index in range(1, len(lines)):
        if "|" in lines[index - 1] and _TABLE_RULE_RE.match(lines[index]):
            return True
    return False


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def mention_at_text(mention_open_ids: list[str] | None) -> str:
    """多个 @ 之间一个空格。没有合法 id 时是空字符串。"""
    ids: list[str] = []
    for item in mention_open_ids or []:
        oid = str(item or "").strip()
        if oid.startswith("ou_") and oid not in ids:
            ids.append(oid)
    return " ".join(f"<at id={oid}></at>" for oid in ids)


def result_card(text: str, mention_open_ids: list[str] | None = None) -> dict[str, Any]:
    """带表格的结果用 2.0 卡片发，富文本消息里的 Markdown 不支持表格。"""
    body = text or "…"
    ats = mention_at_text(mention_open_ids)
    if ats:
        body = ats + "\n" + body
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": body}]
    return _card_v2(reply_card_title(), elements, "blue")


def post_body(
    text: str,
    mention_open_id: str = "",
    mention_open_ids: list[str] | None = None,
) -> str:
    """富文本消息。给了 open_id 时第一段先 @ 这些人；md 标签单独占一段。"""
    ids: list[str] = []
    for item in (mention_open_id, *(mention_open_ids or [])):
        oid = str(item or "")
        if oid.startswith("ou_") and oid not in ids:
            ids.append(oid)
    content: list[list[dict[str, str]]] = []
    if ids:
        content.append([{"tag": "at", "user_id": oid} for oid in ids])
    content.append([{"tag": "md", "text": feishu_text(text)}])
    return json.dumps({"zh_cn": {"title": "", "content": content}}, ensure_ascii=False)


def _callback_button(label: str, value: dict[str, str], *, button_type: str = "default") -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": (label or "选项")[:40]},
        "type": button_type,
        "behaviors": [{"type": "callback", "value": value}],
    }


_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_OPEN_LABEL_LIMIT = 20
_ACTION_PREFIXES = ("打开", "查看", "点开", "点这个链接", "去看", "下载", "确认登录")


def _is_action_label(label: str) -> bool:
    text = " ".join((label or "").split())
    if not text or text.startswith(("http://", "https://")):
        return False
    return text.startswith(_ACTION_PREFIXES)


def action_open_targets(text: str) -> list[tuple[str, str]]:
    """模型写成操作的链接才返回。裸地址、资料标题不返回。"""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in _MD_LINK_RE.finditer(text or ""):
        label = " ".join(match.group(1).split())
        href = match.group(2).rstrip(").,，。")
        if not href or href in seen or not _is_action_label(label):
            continue
        seen.add(href)
        if len(label) > _OPEN_LABEL_LIMIT:
            label = label[: _OPEN_LABEL_LIMIT - 1] + "…"
        found.append((href, label))
    return found


def status_card(
    text: str,
    chat_id: str = "",
    *,
    running: bool = False,
    template: str | None = None,
    subtitle: str = "",
) -> dict[str, Any]:
    """进度卡片和写进卡片的最终结果都用 2.0 卡片，Markdown 表格才能正常显示。

    卡片上没有停止按钮，停止只走 /stop。chat_id 留着是为了不改各处调用。
    """
    del chat_id
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": text or "…"}]
    if running:
        template = "blue"
        subtitle = subtitle or "处理中"
    else:
        template = template or "blue"
    return _card_v2(reply_card_title(), elements, template, subtitle=subtitle)


def _option_label(option: dict[str, Any], fallback: str) -> str:
    return str(option.get("label") or option.get("id") or fallback)


def question_kind(question: dict[str, Any]) -> str:
    kind = str(question.get("kind") or "").strip().lower()
    options = [item for item in (question.get("options") or []) if isinstance(item, dict)]
    if kind in {"text", "input", "string"}:
        return "text"
    if not options:
        return "text"
    if kind in {"multiple", "multi"} or question.get("allow_multiple"):
        return "multiple"
    return "single"


def _question_required(question: dict[str, Any]) -> bool:
    if "required" in question:
        return bool(question.get("required"))
    return True


def _form_field_name(index: int) -> str:
    return f"q{index}"


def _form_option_value(index: int) -> str:
    return f"o{index}"


def _plain(text: str, limit: int) -> str:
    body = " ".join((text or "").split())
    if len(body) <= limit:
        return body
    return body[: limit - 1] + "…"


def _markdown_block(text: str, limit: int) -> str:
    """保留换行，只去掉每行首尾空白。已定内容靠分行来排，不要收成一段。"""
    lines = [line.strip() for line in feishu_text(text or "").replace("\r\n", "\n").split("\n")]
    body = "\n".join(lines).strip()
    if len(body) <= limit:
        return body
    return body[: limit - 1] + "…"


def _split_prompt(text: str) -> tuple[str, str]:
    """第一行是题名，后面各行是这题的说明。说明不跟题名挤在同一行。"""
    raw = (text or "").replace("\r\n", "\n").strip()
    if not raw:
        return "请回复", ""
    head, sep, rest = raw.partition("\n")
    title = _plain(head, 80) or "请回复"
    detail = _markdown_block(rest, 400) if sep else ""
    return title, detail


def _chosen_labels(question: dict[str, Any], chosen_ids: list[str]) -> list[str]:
    wanted = {str(item) for item in chosen_ids if str(item)}
    labels: list[str] = []
    for index, option in enumerate(question.get("options") or [], start=1):
        oid = str(option.get("id") or "")
        label = _option_label(option, str(index))
        if oid in wanted or label in wanted:
            labels.append(label)
    return labels


def ask_plain_text(spec: dict[str, Any]) -> str:
    """卡片发不出去时的文字稿。用户按序号或原文回复。"""
    questions = [item for item in (spec.get("questions") or []) if isinstance(item, dict)]
    lines = [
        str(spec.get("title") or "需要你回复"),
        "",
        "直接回复这条消息。选择题写序号，多选用空格或顿号分隔，填空题直接写内容。",
        "多题各占一行，可以这样回复",
        "1. 2",
        "2. 请整理成一页周报",
        "",
    ]
    intro = _markdown_block(str(spec.get("intro") or ""), 2000)
    if intro:
        lines.append(intro)
        lines.append("")
    for index, question in enumerate(questions, start=1):
        title, detail = _split_prompt(str(question.get("prompt") or ""))
        kind = question_kind(question)
        if kind == "text":
            lines.append(f"{index}. {title}（直接打字）")
            if detail:
                lines.extend(f"   {line}" for line in detail.split("\n"))
            placeholder = _plain(str(question.get("placeholder") or ""), 120)
            if placeholder:
                lines.append(f"   例如：{placeholder}")
            continue
        lines.append(f"{index}. {title}（{'可多选' if kind == 'multiple' else '单选'}）")
        if detail:
            lines.extend(f"   {line}" for line in detail.split("\n"))
        for opt_index, option in enumerate(question.get("options") or [], start=1):
            if not isinstance(option, dict):
                continue
            label = _option_label(option, "")
            if label:
                lines.append(f"   {opt_index}) {_plain(label, 80)}")
    return "\n".join(lines).strip()


def confirm_hint(chat_type: str) -> str:
    """列出内容之后告诉用户怎么回。单聊直接留言，群和话题要 @。"""
    if (chat_type or "") in {"", "p2p"}:
        return "没问题就回复「确认」。要改哪一项，直接留言写明改成什么。"
    return "没问题就 @ 我回复「确认」。要改哪一项，@ 我写明改成什么。"


def ask_listing_text(spec: dict[str, Any], chat_type: str = "") -> str:
    """把要用户确认或选择的内容列成一条文字。不发表单，也不等点击；用户之后留言确认或修改。"""
    questions = [item for item in (spec.get("questions") or []) if isinstance(item, dict)]
    lines = [f"**{_plain(str(spec.get('title') or '需要你确认'), 80)}**"]
    intro = _markdown_block(str(spec.get("intro") or ""), 2000)
    if intro:
        lines.extend(["", intro])
    if questions:
        lines.append("")
    for index, question in enumerate(questions, start=1):
        title, detail = _split_prompt(str(question.get("prompt") or ""))
        kind = question_kind(question)
        if kind == "text":
            value = _plain(str(question.get("default") or ""), 500)
            lines.append(f"{index}. **{title}**：{value or '（空）'}")
            if detail:
                lines.extend(f"   {line}" for line in detail.split("\n"))
            placeholder = _plain(str(question.get("placeholder") or ""), 120)
            if placeholder and not value:
                lines.append(f"   例如：{placeholder}")
            continue
        lines.append(f"{index}. **{title}**（{'可多选' if kind == 'multiple' else '选一个'}）")
        if detail:
            lines.extend(f"   {line}" for line in detail.split("\n"))
        for opt_index, option in enumerate(question.get("options") or [], start=1):
            if not isinstance(option, dict):
                continue
            label = _option_label(option, "")
            if label:
                lines.append(f"   {opt_index}) {_plain(label, 80)}")
    lines.extend(["", confirm_hint(chat_type)])
    return "\n".join(lines).strip()


def plan_listing_text(spec: dict[str, Any], chat_type: str = "") -> str:
    """把计划列成一条文字。不带按钮；用户之后留言接受或提修改意见。"""
    lines = [f"**{_plain(str(spec.get('name') or '计划'), 80)}**", ""]
    lines.extend(_plan_lines(spec))
    if (chat_type or "") in {"", "p2p"}:
        tail = "同意就回复「接受」，我再开始做。要调整就直接留言写明改哪里。"
    else:
        tail = "同意就 @ 我回复「接受」，我再开始做。要调整就 @ 我写明改哪里。"
    lines.extend(["", tail])
    return "\n".join(lines).strip()


def ask_card(
    spec: dict[str, Any],
    token: str,
    picks: dict[str, list[str]] | None = None,
    mention_open_ids: list[str] | None = None,
) -> dict[str, Any]:
    """按布局模板画一张表单。题目数量不写死，说明在上，填写在下。"""
    del picks
    from bridge.feishu.layouts import load_layout, resolve_layout

    layout_id, err = resolve_layout(spec, str(spec.get("layout") or ""))
    if err:
        raise ValueError(err)
    layout = load_layout(layout_id)
    questions = [item for item in (spec.get("questions") or []) if isinstance(item, dict)]
    elements: list[dict[str, Any]] = []
    ats = mention_at_text(mention_open_ids)
    if ats:
        elements.append({"tag": "markdown", "content": ats})
    intro = _markdown_block(str(spec.get("intro") or ""), 2000)
    if intro:
        label = str(layout.get("intro_label") or "").strip()
        if label:
            elements.append({"tag": "markdown", "content": f"**{label}**"})
        intro_row: dict[str, Any] = {"tag": "markdown", "content": intro}
        if elements:
            intro_row["margin"] = _margin_top("4px")
        elements.append(intro_row)
    show_later = bool(layout.get("later") or spec.get("allow_later"))
    hint = _layout_hint(layout, questions, show_later=show_later)
    if hint:
        hint_row: dict[str, Any] = {"tag": "markdown", "content": hint}
        if elements:
            hint_row["margin"] = _margin_top("8px")
        elements.append(hint_row)
    form: dict[str, Any] = {
        "tag": "form",
        "name": "ask_form",
        "direction": "vertical",
        "vertical_spacing": "0px",
        "elements": _form_elements(questions, token, layout),
    }
    if elements:
        form["margin"] = _margin_top("12px")
    elements.append(form)
    if show_later:
        elements.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "我再想想"},
                "type": "default",
                "margin": _margin_top("8px"),
                "behaviors": [{"type": "callback", "value": {"t": token, "k": "ask", "o": "later"}}],
            }
        )
    return _card_v2(str(spec.get("title") or "需要你回复"), elements, "blue", subtitle="等待填写")


def _layout_hint(layout: dict[str, Any], questions: list[dict[str, Any]], *, show_later: bool) -> str:
    hint = str(layout.get("hint") or "").strip()
    has_choice = any(question_kind(question) != "text" for question in questions)
    choice_hint = str(layout.get("choice_hint") or "").strip()
    if has_choice and choice_hint:
        hint = f"{hint}\n{choice_hint}" if hint else choice_hint
    if show_later and hint and "我再想想" not in hint:
        hint += "\n暂时不提交可点「我再想想」。"
    return hint


def _choice_preview(question: dict[str, Any], enabled: bool) -> str:
    """选项少而且短时，先把可选项写在下拉框上面，点开之前就能看见。"""
    if not enabled or question_kind(question) == "text":
        return ""
    labels: list[str] = []
    for option in question.get("options") or []:
        if not isinstance(option, dict):
            continue
        label = _option_label(option, "")
        if label:
            labels.append(_plain(label, 40))
    if not labels or len(labels) > 6 or any(len(item) > 16 for item in labels):
        return ""
    line = "可选：" + "、".join(labels)
    if len(line) > 80:
        return ""
    return line


def _margin_top(px: str) -> str:
    return f"{px} 0px 0px 0px"


def _markdown(content: str, *, size: str = "", margin: str = "") -> dict[str, Any]:
    element: dict[str, Any] = {"tag": "markdown", "content": content}
    if size:
        element["text_size"] = size
    if margin:
        element["margin"] = margin
    return element


def _question_title(index: int, title: str, *, top: str | None = None) -> dict[str, Any]:
    """题名只保留序号和标题。题与题的空隙由调用方传入。"""
    if top is None:
        top = "0px" if index == 0 else "16px"
    return _markdown(f"**{index + 1}. {title}**", margin=_margin_top(top))


def _question_note(text: str) -> dict[str, Any]:
    """备注和题型贴在题名下面，用辅助字号和灰色。"""
    lines = [f"<font color='grey'>{line}</font>" for line in text.split("\n")]
    return _markdown("\n".join(lines), size="notation", margin=_margin_top("4px"))


def _kind_label(kind: str) -> str:
    if kind == "multiple":
        return "可多选"
    if kind == "single":
        return "单选"
    return ""


def _ask_meta_line(kind: str, preview: str) -> str:
    label = _kind_label(kind)
    if not label:
        return ""
    if preview:
        return f"{label} · {preview}"
    return label


def _field_box(field: dict[str, Any]) -> dict[str, Any]:
    field["margin"] = _margin_top("8px")
    return field


def _form_elements(
    questions: list[dict[str, Any]],
    token: str,
    layout: dict[str, Any],
) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    empty_placeholder = str(layout.get("empty_placeholder") or "请输入")
    separate = len(questions) >= 3
    for index, question in enumerate(questions):
        title, detail = _split_prompt(str(question.get("prompt") or ""))
        kind = question_kind(question)
        if separate and index:
            elements.append({"tag": "hr", "margin": _margin_top("12px")})
            top = "8px"
        elif index == 0:
            top = "0px"
        else:
            top = "16px"
        elements.append(_question_title(index, title, top=top))
        if detail:
            elements.append(_question_note(detail))
        meta = _ask_meta_line(kind, _choice_preview(question, bool(layout.get("choice_preview"))))
        if meta:
            elements.append(_question_note(meta))
        name = _form_field_name(index)
        # 确认表允许整格清空。飞书会拦住必填空格，清空就交不出去。
        required = False if layout.get("text_only") else _question_required(question)
        if kind == "text":
            placeholder = _plain(str(question.get("placeholder") or empty_placeholder), 80) or "请输入"
            field: dict[str, Any] = {
                "tag": "input",
                "name": name,
                "required": required,
                "width": "fill",
                "max_length": 1000,
                "placeholder": {"tag": "plain_text", "content": placeholder},
            }
            default = str(question.get("default") or "")
            if default:
                field["default_value"] = feishu_text(default)[:1000]
            elements.append(_field_box(field))
            continue
        placeholder = "可多选" if kind == "multiple" else "请选择"
        options = []
        for opt_index, option in enumerate(question.get("options") or []):
            if not isinstance(option, dict):
                continue
            label = _option_label(option, "")
            if not label:
                continue
            options.append(
                {
                    "text": {"tag": "plain_text", "content": _plain(label, 80)},
                    "value": _form_option_value(opt_index),
                }
            )
        elements.append(
            _field_box(
                {
                    "tag": "multi_select_static" if kind == "multiple" else "select_static",
                    "name": name,
                    "required": required,
                    "placeholder": {"tag": "plain_text", "content": placeholder},
                    "options": options,
                }
            )
        )
    elements.append(
        {
            "tag": "button",
            "name": "submit_btn",
            "text": {"tag": "plain_text", "content": "提交"},
            "type": "primary",
            "form_action_type": "submit",
            "width": "fill",
            "margin": _margin_top("16px"),
            "behaviors": [{"type": "callback", "value": {"t": token, "k": "ask"}}],
        }
    )
    return elements


def _answer_shown(question: dict[str, Any], answer: dict[str, Any] | None) -> str:
    """填写或选择的结果。换行保留，空着的位置仍留在原处。"""
    if not isinstance(answer, dict):
        return "（空）"
    text = str(answer.get("text") or "").strip()
    if not text:
        labels = _chosen_labels(question, [str(item) for item in (answer.get("selectedOptionIds") or [])])
        text = "、".join(labels)
    return _markdown_block(text, 500) or "（空）"


def summary_card(
    spec: dict[str, Any],
    result: dict[str, Any],
    *,
    banner: str = "",
    template: str = "green",
    subtitle: str = "",
) -> dict[str, Any]:
    """提交后的同一张表单：保留标题、说明和题干，填写处换成结果。"""
    questions = [item for item in (spec.get("questions") or []) if isinstance(item, dict)]
    answers = [item for item in (result.get("answers") or []) if isinstance(item, dict)]
    by_id = {str(item.get("questionId") or ""): item for item in answers if str(item.get("questionId") or "")}
    elements: list[dict[str, Any]] = []
    if banner:
        elements.append(_markdown(banner))
    intro = _markdown_block(str(spec.get("intro") or ""), 2000)
    if intro:
        intro_row: dict[str, Any] = {"tag": "markdown", "content": intro}
        if elements:
            intro_row["margin"] = _margin_top("8px")
        elements.append(intro_row)
    for index, question in enumerate(questions):
        title, detail = _split_prompt(str(question.get("prompt") or ""))
        qid = str(question.get("id") or index + 1)
        answer = by_id.get(qid)
        if answer is None and index < len(answers):
            candidate = answers[index]
            cid = str(candidate.get("questionId") or "")
            if not cid or cid == qid:
                answer = candidate
        if index == 0 and (banner or intro):
            top = "12px"
        elif index == 0:
            top = "0px"
        else:
            top = "16px"
        elements.append(_question_title(index, title, top=top))
        if detail:
            elements.append(_question_note(detail))
        kind = _kind_label(question_kind(question))
        if kind:
            elements.append(_question_note(kind))
        elements.append(_markdown(_answer_shown(question, answer), margin=_margin_top("8px")))
    if not questions:
        raw = _markdown_block(str(result.get("text") or ""), 800)
        tail: dict[str, Any] = {"tag": "markdown", "content": raw or "已收到。"}
        if elements:
            tail["margin"] = _margin_top("8px")
        elements.append(tail)
    return _card_v2(str(spec.get("title") or "需要你回复"), elements, template, subtitle=subtitle)


def waiting_card(spec: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """提交已收下。答案留在原处，去掉输入和按钮，模型确认前不能再点。"""
    return summary_card(spec, result, banner="等待操作执行", template="orange", subtitle="已提交，等待执行")


def timeout_card(spec: dict[str, Any]) -> dict[str, Any]:
    """等到超时还没提交：收成摘要，每题标明未填写。"""
    questions = [item for item in (spec.get("questions") or []) if isinstance(item, dict)]
    answers = [
        {
            "questionId": str(question.get("id") or index + 1),
            "selectedOptionIds": [],
            "text": "未填写",
        }
        for index, question in enumerate(questions)
    ]
    return summary_card(
        spec,
        {"outcome": "skipped", "answers": answers},
        banner="超时未填写。",
        template="grey",
        subtitle="已超时",
    )


def closed_card(
    spec: dict[str, Any],
    banner: str,
    *,
    template: str = "grey",
    subtitle: str = "",
) -> dict[str, Any]:
    """这轮已经结束，当时没提交的表单去掉输入和按钮。"""
    elements: list[dict[str, Any]] = [_markdown(banner)]
    intro = _markdown_block(str(spec.get("intro") or ""), 2000)
    if intro:
        elements.append({"tag": "markdown", "content": intro, "margin": _margin_top("8px")})
    return _card_v2(str(spec.get("title") or "需要你回复"), elements, template, subtitle=subtitle)


def later_notice(chat_type: str) -> str:
    """点了「我再想想」之后留在卡片上的那一句。单聊不写 @，群和话题才写。"""
    if (chat_type or "") in {"", "p2p"}:
        return "已暂缓。准备好后直接留言。"
    return "已暂缓。准备好后在这里 @ 我，写上要改的内容。"


def later_card(spec: dict[str, Any], chat_type: str = "") -> dict[str, Any]:
    """点了「我再想想」：去掉表单和按钮。"""
    elements: list[dict[str, Any]] = []
    intro = _markdown_block(str(spec.get("intro") or ""), 2000)
    if intro:
        elements.append({"tag": "markdown", "content": intro})
    note: dict[str, Any] = {
        "tag": "markdown",
        "content": later_notice(chat_type),
    }
    if elements:
        note["margin"] = _margin_top("8px")
    elements.append(note)
    return _card_v2(str(spec.get("title") or "需要你回复"), elements, "grey", subtitle="已暂缓")


def _card_v2(
    title: str,
    elements: list[dict[str, Any]],
    template: str,
    *,
    subtitle: str = "",
) -> dict[str, Any]:
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": (title or reply_card_title())[:40]},
        "template": template,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle[:40]}
    def clean_markdown(element: dict) -> None:
        if element.get("tag") in {"markdown", "lark_md"} and isinstance(element.get("content"), str):
            element["content"] = feishu_text(element["content"])
        for value in element.values():
            if isinstance(value, dict):
                clean_markdown(value)
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, dict):
                        clean_markdown(child)

    for element in elements:
        clean_markdown(element)
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": header,
        "body": {"vertical_spacing": "0px", "elements": elements},
    }


def _plan_lines(spec: dict[str, Any]) -> list[str]:
    overview = str(spec.get("overview") or "").strip()
    plan = str(spec.get("plan") or "").strip()
    todos = spec.get("todos") or []
    lines: list[str] = []
    if overview:
        lines.append(overview)
    if plan:
        lines.append(plan[:3500])
    if todos:
        lines.append("待办：")
        for item in todos[:12]:
            mark = {"completed": "完成", "in_progress": "进行中", "cancelled": "取消"}.get(
                str(item.get("status") or ""), "待做"
            )
            lines.append(f"- [{mark}] {item.get('content') or ''}")
    return lines


def plan_choice_label(outcome: str, reason: str = "") -> str:
    if outcome == "accepted":
        return "接受"
    note = (reason or "").strip()
    if note and note not in {"用户选择先不改", "用户希望调整计划"}:
        return f"先不改（{note[:80]}）"
    return "先不改"


def plan_card(spec: dict[str, Any], token: str) -> dict[str, Any]:
    name = str(spec.get("name") or "计划")
    lines = _plan_lines(spec)
    lines.append("回复「接受」开始做，或说明要改哪里。群里和话题里要 @ 我。")
    accept = _callback_button("接受", {"t": token, "k": "plan", "o": "accept"}, button_type="primary")
    reject = _callback_button("先不改", {"t": token, "k": "plan", "o": "reject"})
    accept["margin"] = _margin_top("8px")
    reject["margin"] = _margin_top("8px")
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": "\n".join(lines)},
        accept,
        reject,
    ]
    return _card_v2(name[:40], elements, "turquoise", subtitle="等待确认")


def plan_done_card(spec: dict[str, Any], outcome: str, reason: str = "") -> dict[str, Any]:
    """选择完成后的同一张计划卡片：保留正文，去掉按钮。"""
    name = str(spec.get("name") or "计划")
    lines = _plan_lines(spec)
    lines.append(f"**已选择：{plan_choice_label(outcome, reason)}**")
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": "\n".join(lines)}]
    if outcome == "accepted":
        template, subtitle = "green", "已确认"
    else:
        template, subtitle = "grey", "已选择先不改"
    return _card_v2(name[:40], elements, template, subtitle=subtitle)
