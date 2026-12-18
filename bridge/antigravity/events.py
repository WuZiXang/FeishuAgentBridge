"""把 `agy acp` 的 JSON-RPC 通知流收成：对话号、进度的一句话、正式回复、用量。

事件形状以 agy 1.5.30 ACP 实测为准：
session/update 里的 sessionUpdate 常见值有 agent_message_chunk、agent_thought_chunk、
tool_call、tool_call_update、usage_update、session_info_update、config_option_update。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

_KIND_PROGRESS = {
    "read": "正在查看",
    "search": "正在搜索",
    "edit": "正在修改文件",
    "write": "正在修改文件",
    "execute": "正在运行命令",
    "think": "正在思考",
}

_TOOL_NAME_PROGRESS = {
    "run_command": "正在运行命令",
    "command_status": "正在运行命令",
    "send_command_input": "正在运行命令",
    "read_file": "正在查看",
    "view_file": "正在查看",
    "list_dir": "正在查看",
    "grep_search": "正在搜索",
    "find_by_name": "正在搜索",
    "search_web": "正在搜索",
    "read_url_content": "正在查看",
    "write_file": "正在修改文件",
    "write_to_file": "正在修改文件",
    "edit_file": "正在修改文件",
    "replace_file_content": "正在修改文件",
    "multi_replace_file_content": "正在修改文件",
    "sed_file": "正在修改文件",
    "invoke_subagent": "正在调用子 Agent",
}


@dataclass
class TurnState:
    session_id: str = ""
    messages: list[str] = field(default_factory=list)
    _message_index: dict[str, int] = field(default_factory=dict)
    _current_message_id: str | None = None
    _last_message_index: int | None = None
    _in_message: bool = False
    usage: dict[str, Any] | None = None
    error: str = ""
    completed: bool = False
    cancelled: bool = False
    config_applied: bool = False
    denied_actions: list[str] = field(default_factory=list)
    events: int = 0

    @property
    def reply(self) -> str:
        """最后一条非空助手消息是正式回复，前面穿插在工具调用前的说明不算。"""
        for text in reversed(self.messages):
            if text.strip():
                return text.strip()
        return ""

    @property
    def saw_output(self) -> bool:
        return bool(self.reply)


def parse_line(line: str) -> dict[str, Any] | None:
    raw = (line or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if str(content.get("type") or "text") == "text":
            return str(content.get("text") or "")
        return ""
    if isinstance(content, list):
        return "".join(_extract_text(item) for item in content)
    return ""


def _tool_progress(update: dict[str, Any]) -> str:
    name = str(update.get("name") or "").strip()
    if name == "call_mcp_tool":
        args = update.get("args") or update.get("rawInput") or {}
        if isinstance(args, dict):
            tool = str(args.get("ToolName") or args.get("tool_name") or args.get("tool") or "").strip()
            if tool:
                return f"正在调用 {tool}"
        return "正在调用工具"
    kind = str(update.get("kind") or "").strip().lower()
    if kind in _KIND_PROGRESS:
        return _KIND_PROGRESS[kind]
    if name in _TOOL_NAME_PROGRESS:
        return _TOOL_NAME_PROGRESS[name]
    if name:
        return f"正在调用 {name}"
    return ""


def apply_update(state: TurnState, update: dict[str, Any]) -> str:
    """把一条 ACP session/update 记进 state，返回要显示的进度；没有就返回空串。"""
    if not isinstance(update, dict):
        return ""
    state.events += 1
    kind = str(update.get("sessionUpdate") or "").strip()
    if kind == "agent_message_chunk":
        text = _extract_text(update.get("content"))
        if not text:
            return ""
        msg_id = str(update.get("messageId") or "").strip()
        if msg_id:
            if msg_id in state._message_index:
                idx = state._message_index[msg_id]
                state.messages[idx] += text
            elif state._in_message and state._current_message_id is None and state._last_message_index is not None:
                # 同一条回复首片省略 messageId、续片首次带出 messageId 时，绑定到当前匿名消息继续拼接。
                idx = state._last_message_index
                state._message_index[msg_id] = idx
                state.messages[idx] += text
            else:
                idx = len(state.messages)
                state.messages.append(text)
                state._message_index[msg_id] = idx
            state._current_message_id = msg_id
            state._last_message_index = idx
            state._in_message = True
        else:
            if state._in_message and state.messages:
                idx = state._last_message_index if state._last_message_index is not None else len(state.messages) - 1
                state.messages[idx] += text
            else:
                idx = len(state.messages)
                state.messages.append(text)
                state._current_message_id = None
                state._last_message_index = idx
                state._in_message = True
        return "正在整理回复" if text.strip() else ""
    if kind == "agent_thought_chunk":
        state._in_message = False
        state._last_message_index = None
        return "正在思考"
    if kind == "tool_call":
        state._in_message = False
        state._current_message_id = None
        state._last_message_index = None
        return _tool_progress(update)
    if kind == "tool_call_update":
        # 迟到的工具状态回执不应切碎正在输出的同一条助手消息。
        return ""
    if kind == "usage_update":
        meta = update.get("_meta")
        if isinstance(meta, dict):
            agy = meta.get("antigravity")
            if isinstance(agy, dict) and isinstance(agy.get("turnUsage"), dict):
                state.usage = dict(agy["turnUsage"])
        return ""
    return ""


_INCOMPLETE_STOP_REASONS = {
    "max_tokens": "回复因达到输出长度上限被截断（stopReason=max_tokens）",
    "max_turn_requests": "回复因达到单轮工具调用上限未完成（stopReason=max_turn_requests）",
    "refusal": "模型拒绝完成本轮回复（stopReason=refusal）",
}


def apply_prompt_result(state: TurnState, result: Any) -> None:
    """消费 session/prompt 返回的结果对象；只有 end_turn 记为完成，其余异常结束保留正文并标记失败。"""
    if not isinstance(result, dict):
        state.completed = False
        if not state.error:
            state.error = "Antigravity 返回了无效的结束结果"
        return
    usage = result.get("usage")
    if isinstance(usage, dict):
        state.usage = dict(usage)
    stop_reason = str(result.get("stopReason") or "").strip().lower()
    if stop_reason == "cancelled":
        state.cancelled = True
        state.completed = False
    elif stop_reason == "end_turn":
        state.completed = True
    elif stop_reason in _INCOMPLETE_STOP_REASONS:
        state.completed = False
        if not state.error:
            state.error = _INCOMPLETE_STOP_REASONS[stop_reason]
    elif stop_reason:
        state.completed = False
        if not state.error:
            state.error = f"本轮回复未正常结束（stopReason={stop_reason}）"
    else:
        state.completed = False
        if not state.error:
            state.error = "Antigravity 未返回结束原因"


def format_usage(usage: dict[str, Any] | None) -> str:
    if not usage:
        return ""
    parts: list[str] = []
    for keys, label in (
        (("inputTokens", "input_tokens"), "输入"),
        (("cachedReadTokens", "cache_read_tokens", "cached_input_tokens"), "其中缓存"),
        (("outputTokens", "output_tokens"), "输出"),
        (("thoughtTokens", "thinking_tokens", "reasoning_output_tokens"), "其中思考"),
    ):
        value = None
        for key in keys:
            candidate = usage.get(key)
            if isinstance(candidate, int) and candidate:
                value = candidate
                break
        if value:
            parts.append(f"{label} {value}")
    return "，".join(parts)
