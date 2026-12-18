from __future__ import annotations

from pathlib import Path
from typing import Any

from bridge.config import (
    ANTIGRAVITY_EFFORTS,
    BACKENDS,
    CODEX_EFFORTS,
    EFFORT_BACKENDS,
    resolve_workspace_target,
)

MAX_BODY_BYTES = 1024 * 1024
EXTERNAL_MODES = {"readonly": "只读", "editable": "可修改"}
DEFAULT_EXTERNAL_LABEL = "本机协作"
MAX_LABEL_LENGTH = 32
MAX_MODEL_LENGTH = 80
PLACEHOLDER_LABELS = frozenset({"本机协作", "default", "默认"})
_ALL_EFFORTS = CODEX_EFFORTS | ANTIGRAVITY_EFFORTS
_UNICODE_LINE_BREAKS = "\u0085\u2028\u2029"


def _has_control_or_linebreak(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in _UNICODE_LINE_BREAKS for ch in text)


def validate_mode(raw: Any) -> str:
    """写权限只对显式指定 editable 的这一轮生效，续聊也不继承。"""
    if raw is None:
        return "readonly"
    if not isinstance(raw, str) or raw not in EXTERNAL_MODES:
        raise ValueError("mode 须为 readonly（只读）或 editable（可修改）")
    return raw


def validate_backend(raw: Any, *, required: bool = False) -> str | None:
    """严格校验后端字段。None 仅表示未传；非法值抛出 ValueError。"""
    allowed = "、".join(BACKENDS)
    if raw is None:
        if required:
            raise ValueError(f"backend 须为 {allowed}")
        return None
    if not isinstance(raw, str) or raw not in BACKENDS:
        raise ValueError(f"backend 须为 {allowed}")
    return raw


def validate_label(
    raw: Any,
    *,
    required: bool = False,
    reject_placeholders: bool = False,
) -> str | None:
    """严格校验用途标签。None 仅表示未传；非法值或禁用占位词抛出 ValueError。"""
    if raw is None:
        if required:
            raise ValueError("label 不能为空，请写明本次调用的具体用途")
        return None
    if not isinstance(raw, str):
        raise ValueError("label 必须是字符串")
    value = raw.strip()
    if not value:
        raise ValueError("label 不能为空，请写明本次调用的具体用途")
    if len(value) > MAX_LABEL_LENGTH:
        raise ValueError(f"label 最多 {MAX_LABEL_LENGTH} 个字符")
    if _has_control_or_linebreak(value):
        raise ValueError("label 不能包含换行或控制字符")
    if reject_placeholders and value.casefold() in PLACEHOLDER_LABELS:
        raise ValueError("label 不能使用缺省占位词（本机协作、default、默认），请写明本次调用的具体用途")
    return value


def validate_model(raw: Any) -> str | None:
    """严格校验模型名。None 仅表示未传；非法值抛出 ValueError。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("model 必须是字符串")
    value = raw.strip()
    if not value:
        raise ValueError("model 不能为空，缺省请不要传该字段")
    if len(value) > MAX_MODEL_LENGTH:
        raise ValueError(f"model 最多 {MAX_MODEL_LENGTH} 个字符")
    if any(ch.isspace() for ch in value) or _has_control_or_linebreak(value):
        raise ValueError("model 不能包含空白或控制字符")
    return value


def validate_effort(raw: Any, *, backend: str | None = None) -> str | None:
    """严格校验思考强度。None 仅表示未传；非法值抛出 ValueError。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("effort 必须是字符串")
    if backend is not None and backend not in EFFORT_BACKENDS:
        raise ValueError("Cursor 后端不支持 effort，只有 Codex 和 Antigravity 支持思考强度")
    value = raw.strip().lower()
    if backend == "antigravity":
        if value not in ANTIGRAVITY_EFFORTS:
            raise ValueError("Antigravity 后端的 effort 须为 low、medium、high、xhigh 或 max")
        return value
    if value not in _ALL_EFFORTS:
        raise ValueError("effort 须为 low、medium、high、xhigh、max 或 ultra")
    return value


def validate_workspace(raw: Any) -> Path | None:
    """严格校验工作区：None 仅表示未传；允许预设别名或本机已存在的绝对路径（保留路径有效字符）。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("workspace 必须是字符串")
    stripped = raw.strip()
    if not stripped or _has_control_or_linebreak(stripped):
        raise ValueError("workspace 不能为空，且不能包含控制字符")
    resolved = resolve_workspace_target(stripped)
    if resolved is None:
        raise ValueError("workspace 必须已在桥的配置中授权且确实存在")
    return resolved
