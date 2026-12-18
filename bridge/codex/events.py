"""把 `codex exec --json` 的事件流收成：对话号、进度的一句话、正式回复、用量。

事件形状以 codex-cli 0.169 实测为准：
thread.started / turn.started / item.started / item.completed / turn.completed / turn.failed / error。
item.type 见过 agent_message、command_execution、mcp_tool_call，其余类型按名字给一句通用进度。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

_ITEM_PROGRESS = {
    "command_execution": "正在运行命令",
    "file_change": "正在修改文件",
    "reasoning": "正在思考",
    "web_search": "正在搜索",
    "todo_list": "正在整理待办",
}


@dataclass
class TurnState:
    thread_id: str = ""
    messages: list[str] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    error: str = ""
    completed: bool = False
    turn_started: bool = False
    events: int = 0

    @property
    def reply(self) -> str:
        """最后一条 agent_message 是正式回复，前面的是过程里的说明。"""
        return self.messages[-1] if self.messages else ""


def parse_line(line: str) -> dict[str, Any] | None:
    raw = (line or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        event = json.loads(raw)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _item_progress(item: dict[str, Any]) -> str:
    kind = str(item.get("type") or "")
    if kind == "mcp_tool_call":
        tool = str(item.get("tool") or "").strip()
        return f"正在调用 {tool}" if tool else "正在调用工具"
    if kind == "agent_message":
        return "正在整理回复"
    return _ITEM_PROGRESS.get(kind, "")


def apply_event(state: TurnState, event: dict[str, Any]) -> str:
    """把一条事件记进 state，返回要显示的进度；没有就返回空串。"""
    state.events += 1
    kind = str(event.get("type") or "")
    if kind == "turn.started" or kind.startswith("item."):
        state.turn_started = True
    if kind == "thread.started":
        state.thread_id = str(event.get("thread_id") or "") or state.thread_id
        return ""
    if kind == "turn.started":
        return "正在处理"
    if kind == "turn.completed":
        state.completed = True
        usage = event.get("usage")
        state.usage = usage if isinstance(usage, dict) else None
        return ""
    if kind in {"turn.failed", "error"}:
        detail = event.get("error")
        if isinstance(detail, dict):
            detail = detail.get("message")
        state.error = str(detail or event.get("message") or "Codex 报告这一轮失败").strip()
        return ""
    item = event.get("item")
    if not isinstance(item, dict):
        return ""
    if kind == "item.completed" and str(item.get("type") or "") == "agent_message":
        text = str(item.get("text") or "").strip()
        if text:
            state.messages.append(text)
        return "正在整理回复"
    if kind == "item.started":
        return _item_progress(item)
    return ""


def format_usage(usage: dict[str, Any] | None) -> str:
    if not usage:
        return ""
    parts = []
    for key, label in (
        ("input_tokens", "输入"),
        ("cached_input_tokens", "其中缓存"),
        ("output_tokens", "输出"),
        ("reasoning_output_tokens", "其中思考"),
    ):
        value = usage.get(key)
        if isinstance(value, int) and value:
            parts.append(f"{label} {value}")
    return "，".join(parts)
