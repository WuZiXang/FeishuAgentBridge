from __future__ import annotations

import re
from typing import Any, Mapping

# 进度卡片只留当前步骤，不带路径和文件名。
_STEP_LIMIT = 60
_PATH_IN_STEP = re.compile(
    r"`[^`]{0,200}`"
    r"|[A-Za-z]:\\[^\s，。！？；、]{0,240}"
    r"|/(?:[\w.-]+/){1,}[\w.-]+"
    r"|[\w.-]+\.(?:py|md|lua|cs|json|csv|txt|xlsx)\b"
)


def clean_step(text: str) -> str:
    """收成一句中文步骤。去掉路径和文件名，太短或没有中文就不要。"""
    sentence = _PATH_IN_STEP.sub(" ", text or "")
    sentence = " ".join(sentence.split())
    if len(re.findall(r"[\u4e00-\u9fff]", sentence)) < 4:
        return ""
    if len(sentence) > _STEP_LIMIT:
        sentence = sentence[: _STEP_LIMIT - 1] + "…"
    return sentence


def step_goal(text: str) -> str:
    """取这段话的最后一句当当前步骤。工具已经开始，没写句号也算说完。"""
    raw = " ".join((text or "").split())
    if not raw:
        return ""
    parts = [part.strip() for part in re.split(r"(?<=[。！？])", raw) if part.strip()]
    if not parts:
        return ""
    return clean_step(parts[-1])


class ReplyAssembler:
    """按流收正文。SDK 每条只给新增的一小段，原样接上，换行和空格照留，不改写也不去重。
    工具前后两段之间空一行，表格和标题才不会接在上一句后面。"""

    def __init__(self) -> None:
        self.current = ""
        self._new_segment = False

    def end_segment(self) -> None:
        self._new_segment = bool(self.current)

    def assistant(self, chunk: str) -> None:
        if self._new_segment and chunk.strip():
            self._new_segment = False
            self.current = self.current.rstrip("\n") + "\n\n" + chunk.lstrip("\n")
            return
        self.current += chunk

    def reply(self) -> str:
        return self.current


def assemble_reply(events: list[tuple[str, str]]) -> str:
    """按事件收正式回复。工具把正文分成两段，思考不分段，都不把已经收过的正文丢掉。"""
    box = ReplyAssembler()
    for kind, payload in events:
        if kind == "assistant":
            box.assistant(payload)
        elif kind == "tool":
            box.end_segment()
    return box.reply()


def select_formal_reply(*, streamed: str, sdk_result: str) -> tuple[str, bool]:
    """选出写进飞书的正文，以及算不算模型已经写出内容。退回句不算。不收掉换行。

    SDK 的最终结果就是模型最后一段回复，md 原样，优先用它。停止、超时或读流失败没有结果时，才用流里收到的正文。
    """
    for text in (sdk_result or "", streamed or ""):
        if text.strip():
            return text, True
    return "", False


def _collect_texts(value: Any, into: list[str]) -> None:
    if isinstance(value, str) and value.strip():
        into.append(value)
        return
    if isinstance(value, Mapping):
        text = value.get("text")
        if isinstance(text, str) and text.strip():
            into.append(text)
        for key in (
            "userMessage",
            "assistantMessage",
            "thinkingMessage",
            "content",
            "value",
            "turn",
            "steps",
            "message",
        ):
            if key in value:
                _collect_texts(value.get(key), into)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _collect_texts(item, into)
        return
    text = getattr(value, "text", None)
    if isinstance(text, str) and text.strip():
        into.append(text)
    content = getattr(value, "content", None)
    if content is not None:
        _collect_texts(content, into)


def _assistant_text(message: Any) -> str:
    content = getattr(getattr(message, "message", None), "content", None) or []
    parts: list[str] = []
    for block in content:
        if isinstance(block, Mapping):
            if block.get("type") == "text" and block.get("text"):
                parts.append(str(block.get("text")))
            continue
        if getattr(block, "type", "") == "text" and getattr(block, "text", ""):
            parts.append(str(block.text))
    return "".join(parts)


def tool_line_is_bare(tool_line: str) -> bool:
    """查看、搜索、修改、执行本身没有步骤，要换成当前在做什么。"""
    head = (tool_line or "").split("（", 1)[0].strip()
    return head in {"查看", "搜索", "修改", "执行"}


def _tool_step(message: Any) -> str:
    """工具自己带的中文说明可以当当前步骤。命令和路径不要。"""
    args = getattr(message, "args", None)
    if not isinstance(args, Mapping):
        return ""
    texts: list[str] = []
    details = args.get("mcpDetails")
    if isinstance(details, Mapping):
        texts.append(str(details.get("description") or ""))
    texts.append(str(args.get("description") or ""))
    for text in texts:
        cleaned = clean_step(text)
        if cleaned:
            return cleaned
    return ""


def _tool_line(message: Any) -> str:
    name = str(getattr(message, "name", "") or "工具")
    status = str(getattr(message, "status", "") or "")
    key = name.lower()
    actions = {
        "read": "查看",
        "glob": "查看",
        "ls": "查看",
        "grep": "搜索",
        "websearch": "搜索",
        "edit": "修改",
        "write": "修改",
        "delete": "修改",
        "shell": "执行",
    }
    labels = {
        "task": "子任务",
        "ask_user": "等待你选择",
        "submit_plan": "等待你确认计划",
        "update_todos": "更新待办",
        "post_chat": "发到当前对话",
        "set_reply_mentions": "登记正式回复要@的人",
        "lookup_mentions": "查询可@的人",
        "get_chat_name": "读取群名",
        "report_image": "发送图片",
        "bind_workspace": "切换话题目录",
        "bind_group_default": "记下群默认目录",
        "set_group_reply_mode": "切换回复方式",
        "open_topic": "单独开话题",
    }
    line = actions.get(key) or labels.get(key) or name
    if status and status not in {"running", "completed"}:
        line += f"（{status}）"
    return line


def _progress_line(phase: str, tool_line: str) -> str:
    if phase == "tool" and tool_line:
        return tool_line
    if phase == "writing":
        return "正在整理回复"
    return "正在思考"


def _format_usage(usage: Any) -> str:
    if usage is None:
        return ""
    total = getattr(usage, "total_tokens", None)
    if total is None:
        return ""
    text = (
        f"用量：输入 {getattr(usage, 'input_tokens', 0)}，"
        f"输出 {getattr(usage, 'output_tokens', 0)}，合计 {total}"
    )
    reasoning = getattr(usage, "reasoning_tokens", None)
    if reasoning:
        text += f"，推理 {reasoning}"
    return text
