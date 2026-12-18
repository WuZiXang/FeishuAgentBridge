"""Run agy in a dedicated profile, with per-request ACP checks for every turn."""

from __future__ import annotations

import base64
import codecs
import io
import json
import mimetypes
import os
import re
import stat
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Any, Callable, Collection, Mapping

from bridge.antigravity.events import (
    TurnState,
    apply_prompt_result,
    apply_update,
    format_usage,
    parse_line,
)
from bridge.antigravity.locate import (
    ANTIGRAVITY_PREFIX,
    antigravity_environment,
    conversation_of,
    find_antigravity,
    list_models,
    record_models,
    refresh_models_async,
    strip_proxy_env,
)
from bridge.codex.workspace import BRIDGE_MCP_NAME, workspace_mcp_specs
from bridge.codex.runtime import (
    PIPE_CHUNK,
    PIPE_POLL_SEC,
    SHIM_PATH,
    STDERR_TAIL_BYTES,
    TURN_IDLE_LIMIT_SEC,
    TURN_MAX_SEC,
    WATCHDOG_TICK_SEC,
    _UTF8_ENV,
    _read_pipe,
    _remaining_output,
)
from bridge.codex.toolhost import ToolHost
from bridge.config import (
    AppConfig,
    console_python,
    mask_proxy_url,
    proxy_secret_values,
)
from bridge.paths import (
    ANTIGRAVITY_STATE_DIR,
    API_KEY_FILE,
    BRIDGE_STATE_DIR,
    CATALOG_PATH,
    CONFIG_PATH,
    DATA_DIR,
    ROOT,
    SECRETS_PATH,
)
from bridge.prompts import CATALOG_HINT
from bridge.system.processes import kill_tree

LogFn = Callable[[str], None]

ACP_CLI_DIR_NAME = "feishu-bridge"
HANDSHAKE_TIMEOUT_SEC = 60.0
SESSION_OPEN_TIMEOUT_SEC = 120.0
CLEANUP_GRACE_SEC = 1.5
CLEANUP_KILL_WAIT_SEC = 3.0
STOP_SPAWN_WAIT_SEC = 5.0
WATCHDOG_JOIN_TIMEOUT_SEC = 2.0
REAP_RETRY_COUNT = 5
REAP_RETRY_INTERVAL_SEC = 1.0
STDERR_LOG_TAIL_CHARS = 600

MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_INLINE_IMAGE_B64_BYTES = 20 * 1024 * 1024
MIN_DOWNSCALE_BUDGET_BYTES = 256 * 1024

_RESUME_NOT_FOUND_CODES = frozenset({-32002})
_RESUME_NOT_FOUND_REASONS = frozenset({"session_not_found", "unknown_session", "conversation_not_found"})
_RESUME_NOT_FOUND_EXACT_MESSAGES = frozenset(
    {
        "resource not found",
        "session not found",
        "conversation not found",
        "unknown session",
        "unknown conversation",
        "no such session",
        "no such conversation",
    }
)
_RECURSIVE_SEARCH_TOOLS = frozenset({"grep_search", "find_by_name"})
_MAX_RECURSIVE_AUDIT_ENTRIES = 50_000

_READ_ONLY_BUILTIN_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "list_dir",
        "grep_search",
        "find_by_name",
        "search_web",
        "read_url_content",
    }
)
_WRITE_BUILTIN_TOOLS = frozenset(
    {
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "sed_file",
    }
)
_PATH_ARG_KEYS = (
    "Path",
    "path",
    "TargetFile",
    "target_file",
    "AbsolutePath",
    "DirectoryPath",
    "SearchPath",
    "SearchDirectory",
    "FilePath",
    "file_path",
)


def _acp_env_list(env: Mapping[str, str]) -> list[dict[str, str]]:
    return [{"name": str(key), "value": str(value)} for key, value in env.items()]


def _acp_stdio_server(name: str, command: str, args: list[str], env: Mapping[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "command": command,
        "args": list(args),
        "env": _acp_env_list(strip_proxy_env(env)),
    }


def _downscale_image_to_jpeg(path: Path, max_raw_bytes: int) -> bytes | None:
    """将超限图片按递减分辨率与质量压缩为 JPEG，放进单图/整轮预算；失败返回 None。"""
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as img:
                img.load()
                if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                    bg = Image.new("RGB", img.size, (255, 255, 255))
                    rgba = img.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    base = bg
                else:
                    base = img.convert("RGB")
    except (OSError, ValueError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None

    for max_side in (2048, 1536, 1024, 768, 512):
        resized = base.copy()
        resized.thumbnail((max_side, max_side))
        for quality in (85, 70, 55):
            buf = io.BytesIO()
            try:
                resized.save(buf, format="JPEG", quality=quality, optimize=True)
            except OSError:
                continue
            raw = buf.getvalue()
            if 0 < len(raw) <= max_raw_bytes:
                return raw
    return None


def _encode_image_for_acp(path: Path, max_raw_bytes: int) -> tuple[str | None, str, bool]:
    """返回 (mime, base64_or_reason, downscaled)。失败时 mime 为 None，第二项为可读原因。"""
    if not path.is_file():
        return None, "本地图片文件不存在或已失效", False
    try:
        size = path.stat().st_size
    except OSError as exc:
        return None, f"无法读取文件（{exc.strerror or exc}）", False
    if size <= 0:
        return None, "图片文件为空", False
    if max_raw_bytes <= 0:
        return None, "已超过整轮视觉输入总大小上限", False
    if size <= max_raw_bytes:
        try:
            data = path.read_bytes()
        except OSError as exc:
            return None, f"读取失败（{exc.strerror or exc}）", False
        mime = (mimetypes.guess_type(path.name)[0] or "").strip().lower()
        if not mime.startswith("image/"):
            mime = "image/png"
        return mime, base64.b64encode(data).decode("ascii"), False
    if max_raw_bytes < MIN_DOWNSCALE_BUDGET_BYTES:
        return None, "剩余整轮视觉输入预算不足", False
    compressed = _downscale_image_to_jpeg(path, max_raw_bytes)
    if compressed is not None:
        return "image/jpeg", base64.b64encode(compressed).decode("ascii"), True
    return None, f"超过体积上限（原件 {size / (1024 * 1024):.1f} MiB 且降采样未能压到上限内）", False


def _build_prompt_blocks(
    text: str,
    image_paths: list[str],
    *,
    emit: LogFn | None = None,
) -> list[dict[str, Any]]:
    image_blocks: list[dict[str, Any]] = []
    inlined: list[str] = []
    fallbacks: list[tuple[str, str]] = []
    used_b64_bytes = 0

    for raw in image_paths:
        path = Path(raw)
        remaining_b64 = MAX_TOTAL_INLINE_IMAGE_B64_BYTES - used_b64_bytes
        remaining_raw = (remaining_b64 * 3) // 4
        budget_raw = min(MAX_INLINE_IMAGE_BYTES, remaining_raw)
        mime, payload, downscaled = _encode_image_for_acp(path, budget_raw)
        if mime is None:
            fallbacks.append((str(path), payload))
            continue
        encoded_len = len(payload)
        if used_b64_bytes + encoded_len > MAX_TOTAL_INLINE_IMAGE_B64_BYTES:
            fallbacks.append((str(path), "超过整轮视觉输入总大小上限"))
            continue
        used_b64_bytes += encoded_len
        image_blocks.append({"type": "image", "mimeType": mime, "data": payload})
        inlined.append(f"{path}（已压缩送入）" if downscaled else str(path))

    final_text = text
    if fallbacks:
        if emit is not None:
            emit(
                "Antigravity 部分图片未能作为视觉块内联，已回退为路径说明："
                + "；".join(f"{p}（{reason}）" for p, reason in fallbacks)
            )
        notes = ["", "【视觉输入补充说明】"]
        if inlined:
            notes.append("以下图片已实际作为视觉输入附上：")
            notes.extend(f"- {item}" for item in inlined)
        else:
            notes.append("本轮没有任何图片成功内联为视觉输入，请忽略上文“图片已作为视觉输入附上”的默认提示。")
        notes.append("以下图片未能内联为视觉输入，请勿假定已看到其画面，需要时请查看本地原件或说明限制：")
        notes.extend(f"- {p}（原因：{reason}）" for p, reason in fallbacks)
        final_text = final_text.rstrip() + "\n" + "\n".join(notes)

    return [{"type": "text", "text": final_text}, *image_blocks]


def _rpc_error_text(error: Any) -> str:
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        data = error.get("data")
        if isinstance(data, str) and data.strip() and data.strip() not in message:
            message = f"{message} ({data.strip()})" if message else data.strip()
        if message:
            return message
        code = error.get("code")
        if code is not None:
            return f"ACP 错误码 {code}"
    return str(error or "Antigravity 返回未知错误").strip()


def _matches_session_missing_text(text: str, session_id: str) -> bool:
    normalized = " ".join(str(text or "").strip().lower().split())
    if not normalized:
        return False
    if normalized in _RESUME_NOT_FOUND_EXACT_MESSAGES or normalized in _RESUME_NOT_FOUND_REASONS:
        return True
    sid = (session_id or "").strip().lower()
    if sid:
        escaped_sid = re.escape(sid)
        pattern = (
            rf"^(?:(?:session|conversation)(?:\s+id)?\s+['\"`]?{escaped_sid}['\"`]?\s+not\s+found"
            rf"|(?:unknown|no\s+such)\s+(?:session|conversation)(?:\s+id)?\s+['\"`]?{escaped_sid}['\"`]?)$"
        )
        return bool(re.fullmatch(pattern, normalized))
    return False


def _is_resume_not_found(error: Any, *, session_id: str = "") -> bool:
    """结构化会话缺失原因优先；其余情形必须同时满足 -32002、主文案匹配且附加 data 不冲突。"""
    if not isinstance(error, dict):
        return False
    data = error.get("data")
    if isinstance(data, dict):
        explicit_fields: list[str] = []
        for key in ("reason", "code", "error", "type", "resource", "kind"):
            val = str(data.get(key) or "").strip().lower()
            if not val:
                continue
            explicit_fields.append(val)
            if val in _RESUME_NOT_FOUND_REASONS:
                return True
        if explicit_fields:
            return False
    if error.get("code") not in _RESUME_NOT_FOUND_CODES:
        return False
    if not _matches_session_missing_text(str(error.get("message") or ""), session_id):
        return False
    if data is None or data == {}:
        return True
    if isinstance(data, str):
        return (not data.strip()) or _matches_session_missing_text(data, session_id)
    return False


def _pick_permission_option(params: dict[str, Any], *, allow: bool = True) -> str | None:
    """严格按 ACP option.kind 选择单次许可或拒绝选项，绝不凭 optionId 文字跨类型匹配或回退 allow_always。"""
    options = params.get("options") if isinstance(params, dict) else None
    if not isinstance(options, list) or not options:
        return None
    if allow:
        for item in options:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            opt_id = str(item.get("optionId") or "").strip()
            if opt_id and kind == "allow_once":
                return opt_id
        return None
    for preferred_kind in ("reject_once", "reject_always"):
        for item in options:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            opt_id = str(item.get("optionId") or "").strip()
            if opt_id and kind == preferred_kind:
                return opt_id
    for item in options:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        opt_id = str(item.get("optionId") or "").strip()
        if not kind and opt_id.lower() in {"deny", "reject"}:
            return opt_id
    return None


def _collect_tool_paths(tool_call: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for item in locations:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                paths.append(item["path"].strip())
    for container_key in ("args", "rawInput"):
        args = tool_call.get(container_key)
        if not isinstance(args, dict):
            continue
        for key in _PATH_ARG_KEYS:
            raw = args.get(key)
            if isinstance(raw, str) and raw.strip():
                paths.append(raw.strip())
    return paths


def _acp_path(raw: str, workspace: Path) -> Path | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    # agy 在 Windows 上有时会在盘符前多加一个斜杠
    if os.name == "nt" and len(cleaned) >= 3 and cleaned[0] == "/" and cleaned[2] == ":":
        cleaned = cleaned[1:]
    candidate = Path(cleaned)
    # 盘符相对路径可能按另一个盘的当前目录解析。
    if candidate.drive and not candidate.root:
        return None
    if not candidate.is_absolute():
        candidate = workspace / candidate
    # 在访问文件系统前拒绝 UNC 和设备路径，避免网络访问或通过共享别名绕过本机路径保护。
    if os.name == "nt" and (candidate.drive.startswith("\\\\") or os.path.isreserved(candidate)):
        return None
    return candidate


def _normalize_acp_path(raw: str, workspace: Path) -> Path | None:
    candidate = _acp_path(raw, workspace)
    if candidate is None:
        return None
    try:
        resolved = candidate.resolve()
        if os.name == "nt" and resolved.drive.startswith("\\\\"):
            return None
        return resolved
    except (OSError, ValueError):
        return None


def _protected_bridge_files() -> tuple[Path, ...]:
    files = (SECRETS_PATH, API_KEY_FILE, CONFIG_PATH, ROOT / ".cursor_api_key.bak")
    resolved: list[Path] = []
    for item in files:
        try:
            resolved.append(item.resolve())
        except OSError:
            continue
    return tuple(resolved)


def _protected_bridge_dirs() -> tuple[Path, ...]:
    dirs = (BRIDGE_STATE_DIR, DATA_DIR)
    resolved: list[Path] = []
    for item in dirs:
        try:
            resolved.append(item.resolve())
        except OSError:
            continue
    return tuple(resolved)


def _is_sensitive_filename(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    if low == ".env" or (low.startswith(".env.") and low != ".env.example"):
        return True
    if low in {"secrets.json", ".cursor_api_key", ".cursor_api_key.bak"}:
        return True
    return False


def _dir_contains_sensitive_files(root_dir: Path) -> bool:
    """有界全量扫描递归搜索目录（不跳过任何子目录），发现敏感文件、任意符号链接/目录联接或超限时一律 fail-closed。"""
    protected_files = _protected_bridge_files()
    protected_dirs = _protected_bridge_dirs()
    visited = 0
    stack: list[Path] = [root_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited > _MAX_RECURSIVE_AUDIT_ENTRIES:
                        return True
                    name = entry.name
                    if _is_sensitive_filename(name):
                        return True
                    entry_path = Path(entry.path)
                    try:
                        # 无法约束外部搜索工具不跟随链接，任意符号链接/目录联接一律 fail-closed。
                        if entry.is_symlink() or entry_path.is_junction():
                            return True
                    except OSError:
                        return True
                    try:
                        resolved = entry_path.resolve()
                    except OSError:
                        return True
                    if any(resolved == pf for pf in protected_files) or any(
                        resolved == pd or resolved.is_relative_to(pd) for pd in protected_dirs
                    ):
                        return True
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry_path)
                    except OSError:
                        return True
        except OSError:
            return True
    return False


def _is_bridge_secret_path(resolved: Path, *, recursive: bool = False) -> bool:
    if _is_sensitive_filename(resolved.name):
        return True
    protected_files = _protected_bridge_files()
    protected_dirs = _protected_bridge_dirs()
    for secret_file in protected_files:
        if resolved == secret_file:
            return True
        if recursive and secret_file.is_relative_to(resolved):
            return True
    for secret_dir in protected_dirs:
        if resolved == secret_dir or resolved.is_relative_to(secret_dir):
            return True
        if recursive and secret_dir.is_relative_to(resolved):
            return True
    if recursive:
        if resolved.is_dir():
            return _dir_contains_sensitive_files(resolved)
        if resolved.is_file():
            return False
        # 递归搜索目标既不是已存在普通目录也不是普通文件（例如缺失路径或未展开通配模式）时 fail-closed。
        return True
    return False


_WRITE_PROTECTED_NAMES = frozenset({".git", ".codex", ".cursor", ".agents"})
_COMMAND_DENIAL = "执行操作 run_command"
_FILE_TOOLS = "列目录用 list_dir，查找文件用 find_by_name，搜索内容用 grep_search，读取文件用 view_file。"


def _is_allowed_file(raw: str, workspace: Path, *, read_only: bool, outbox: Path | None) -> bool:
    resolved = _normalize_acp_path(raw, workspace)
    if resolved is None or _is_bridge_secret_path(resolved):
        return False
    try:
        if outbox and resolved.parent == outbox:
            ws_root = outbox
        elif not read_only:
            ws_root = workspace.resolve()
            if resolved == ws_root or not resolved.is_relative_to(ws_root):
                return False
        else:
            return False
        if any(part.casefold() in _WRITE_PROTECTED_NAMES for part in resolved.relative_to(ws_root).parts):
            return False
        # 同时核验原始路径，拒绝软链接、目录联接和指向其他位置的硬链接。
        current = _acp_path(raw, workspace)
        if current is None:
            return False
        for node in (current, *current.parents):
            if node.is_symlink() or node.is_junction():
                return False
            # Windows 8.3 短路径必须展开后才能与工作区根匹配。
            if node.resolve() == ws_root:
                break
        else:
            return False
        try:
            info = resolved.stat()
        except FileNotFoundError:
            return True
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except OSError:
        return False


def _decide_permission(
    params: dict[str, Any],
    *,
    workspace: Path,
    allowed_bridge_tools: Collection[str],
    allowed_servers: Collection[str] = (),
    inbox: Path | None = None,
    outbox: Path | None = None,
    read_only: bool = True,
) -> tuple[bool, str]:
    """仅允许当前回合的工具与文件操作，拒绝删除、shell 和未知请求。"""
    tc = params.get("toolCall") if isinstance(params, dict) else None
    if not isinstance(tc, dict):
        return False, "缺少 toolCall 描述"
    name = str(tc.get("name") or "").strip()
    kind = str(tc.get("kind") or "").strip().lower()
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    if not args and isinstance(tc.get("rawInput"), dict):
        args = tc["rawInput"]

    if name == "call_mcp_tool":
        server = str(args.get("ServerName") or args.get("server_name") or "").strip()
        tool = str(args.get("ToolName") or args.get("tool_name") or args.get("tool") or "").strip()
        if server == BRIDGE_MCP_NAME and tool in allowed_bridge_tools:
            return True, ""
        if not read_only and server in allowed_servers and tool:
            return True, ""
        return False, f"MCP 工具 {server or '?'}.{tool or '?'}"

    if name == "run_command":
        return False, _COMMAND_DENIAL
    if kind in {"delete", "execute", "move"} or name == "delete_file":
        return False, f"执行操作 {name or kind}"

    if kind in {"edit", "write"} or name in _WRITE_BUILTIN_TOOLS:
        if name and name not in _WRITE_BUILTIN_TOOLS:
            return False, f"未知写操作 {name}"
        paths = _collect_tool_paths(tc)
        if paths and all(_is_allowed_file(p, workspace, read_only=read_only, outbox=outbox) for p in paths):
            return True, ""
        return False, f"写操作 {name or kind}"

    if kind in {"read", "search", "think"} or name in _READ_ONLY_BUILTIN_TOOLS:
        if name and name not in _READ_ONLY_BUILTIN_TOOLS:
            return False, f"未知操作 {name}"
        is_recursive = kind == "search" or name in _RECURSIVE_SEARCH_TOOLS
        paths = _collect_tool_paths(tc)
        if not paths and (kind in {"read", "search"} or name in _READ_ONLY_BUILTIN_TOOLS - {"search_web", "read_url_content"}):
            paths = [str(workspace)]
        for raw_path in paths:
            raw_candidate = _acp_path(raw_path, workspace)
            if is_recursive and raw_candidate is not None:
                try:
                    if raw_candidate.is_symlink() or raw_candidate.is_junction():
                        return False, "递归搜索目标为符号链接或目录联接"
                except OSError:
                    return False, "无法核验递归搜索目标路径"
            resolved = _normalize_acp_path(raw_path, workspace)
            if resolved is None or _is_sensitive_filename(resolved.name):
                return False, "读取目标无法核验或包含敏感数据"
            if inbox and not is_recursive and resolved.is_relative_to(inbox):
                continue
            # 仅读桥规则下的 Markdown 正文，不允许列目录、递归查找或写入桥目录。
            if (name == "view_file" and not is_recursive and resolved.suffix.lower() == ".md"
                    and resolved.is_relative_to(CATALOG_PATH.parent) and resolved.is_file()
                    and not _is_bridge_secret_path(resolved)):
                continue
            if not resolved.is_relative_to(workspace.resolve()) and not (outbox and resolved.is_relative_to(outbox)):
                return False, "读取目标超出本轮工作区范围"
            if _is_bridge_secret_path(resolved, recursive=is_recursive):
                return False, "读取或搜索无法核验或受保护的凭据/状态路径"
        return True, ""

    return False, f"执行操作 {name or kind or 'unknown'}"


def _redact_text(text: str, secrets: Collection[str]) -> str:
    """基于区间合并的脱敏：同时覆盖共前缀与不同起点交叠的多个凭证，绝不残留交叠后缀。"""
    if not text or not secrets:
        return text
    unique = tuple(sorted({item for item in secrets if item}, key=len, reverse=True))
    if not unique:
        return text
    intervals: list[tuple[int, int]] = []
    for secret in unique:
        step = len(secret)
        start = 0
        while True:
            idx = text.find(secret, start)
            if idx < 0:
                break
            intervals.append((idx, idx + step))
            start = idx + 1
    if not intervals:
        return text
    intervals.sort()
    merged: list[tuple[int, int]] = [intervals[0]]
    for lo, hi in intervals[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    parts: list[str] = []
    cursor = 0
    for lo, hi in merged:
        if lo > cursor:
            parts.append(text[cursor:lo])
        parts.append("***")
        cursor = hi
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


class _StreamingStderrRedactor:
    """基于覆盖掩码与未定尾部窗口的流式脱敏器：严格覆盖共前缀、跨块与不同起点交叠凭证，零后缀泄漏。"""

    def __init__(self, secrets: Collection[str], *, limit: int = STDERR_TAIL_BYTES) -> None:
        self._secrets = tuple(sorted({item for item in secrets if item}, key=len, reverse=True))
        self._max_secret = max((len(item) for item in self._secrets), default=0)
        self._limit = max(int(limit), STDERR_LOG_TAIL_CHARS)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._safe = ""
        self._raw = ""
        self._carry_mask: list[bool] = []
        self._last_was_redacted = False

    def _drain(self, *, final: bool) -> None:
        raw = self._raw
        if not raw:
            return
        if not self._secrets:
            self._safe = (self._safe + raw)[-self._limit :]
            self._raw = ""
            self._carry_mask = []
            self._last_was_redacted = False
            return
        total = len(raw)
        safe_cut = total if final else total - self._max_secret
        if safe_cut <= 0:
            return
        covered = [False] * total
        carry_len = min(len(self._carry_mask), total)
        if carry_len:
            covered[:carry_len] = self._carry_mask[:carry_len]
        for secret in self._secrets:
            step = len(secret)
            start = 0
            while True:
                idx = raw.find(secret, start)
                if idx < 0:
                    break
                covered[idx : idx + step] = [True] * step
                start = idx + 1
        out: list[str] = []
        in_redacted = self._last_was_redacted
        for idx in range(safe_cut):
            if covered[idx]:
                if not in_redacted:
                    out.append("***")
                    in_redacted = True
            else:
                out.append(raw[idx])
                in_redacted = False
        self._safe = (self._safe + "".join(out))[-self._limit :]
        self._raw = raw[safe_cut:]
        self._carry_mask = covered[safe_cut:]
        self._last_was_redacted = in_redacted

    def feed(self, raw: bytes) -> None:
        if not raw:
            return
        self._raw += self._decoder.decode(raw, final=False)
        self._drain(final=False)

    def finish(self) -> str:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._raw += tail
        self._drain(final=True)
        return self._safe


class AntigravityRuntime:
    def __init__(
        self,
        config: AppConfig,
        log: LogFn | None = None,
        *,
        on_models_updated: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self._log = log or (lambda _msg: None)
        self._on_models_updated = on_models_updated
        self._host = ToolHost(self._emit, label="Antigravity")
        self._guard = threading.Lock()
        self._cond = threading.Condition(self._guard)
        self._procs: dict[str, subprocess.Popen] = {}
        self._all_procs: set[subprocess.Popen] = set()
        self._spawning = 0
        self._open: set[str] = set()
        self._cancelled: set[str] = set()
        self._turn_cancels: dict[int, tuple[str, threading.Event]] = {}
        self._next_turn_id = 0
        self._gate_slots: dict[str, dict[str, Any]] = {}
        self._last_usage: dict[str, str] = {}
        self._stopping = False

    def _current_proxy_secrets(self, extra_secrets: Collection[str] = ()) -> list[str]:
        current = proxy_secret_values(str(getattr(self.config, "antigravity_proxy", "") or ""))
        return sorted({*current, *(s for s in extra_secrets if s)}, key=len, reverse=True)

    def _redact(self, text: str, extra_secrets: Collection[str] = ()) -> str:
        return _redact_text(text, self._current_proxy_secrets(extra_secrets))

    def _emit(self, message: str, *, extra_secrets: Collection[str] = ()) -> None:
        self._log(self._redact(str(message), extra_secrets))

    def _notify_models_updated(self) -> None:
        if self._on_models_updated is not None:
            try:
                self._on_models_updated()
            except Exception:
                pass

    # ---- 生命周期 ----

    @property
    def started(self) -> bool:
        with self._guard:
            if self._stopping:
                return False
        return self.binary() is not None

    def binary(self) -> Path | None:
        return find_antigravity(str(getattr(self.config, "antigravity_bin", "") or ""))

    def start(self) -> None:
        with self._guard:
            self._stopping = False
        binary = self.binary()
        if binary is None:
            self._emit("没有找到 agy 命令行，绑定了 Antigravity 的对话会报错。安装 agy，或把路径写进 config.json 的 antigravity_bin")
            return
        self._host.start()
        refresh_models_async(self.config, on_done=lambda _items: self._notify_models_updated())
        proxy_shown = mask_proxy_url(str(getattr(self.config, "antigravity_proxy", "") or "")) or "直连"
        self._emit(f"Antigravity 后端可用：{binary}（代理：{proxy_shown}）")

    def request_stop(self) -> None:
        with self._guard:
            self._stopping = True
            self._cancelled.update(self._open)
            turn_events = [event for _key, event in self._turn_cancels.values()]
            slots = list(self._gate_slots.values())
        for event in turn_events:
            event.set()
        for slot in slots:
            event = getattr(slot.get("gate"), "stop_event", None)
            if event is not None:
                event.set()

    def stop(self) -> bool:
        """停止全部活跃与正在拉起的进程。全部确认停止并回收返回 True，超时仍有拉起或存活进程返回 False。"""
        self.request_stop()
        deadline = time.monotonic() + STOP_SPAWN_WAIT_SEC
        with self._cond:
            while self._spawning > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            still_spawning = self._spawning
            procs = list(self._all_procs)
            names = {proc: key for key, proc in self._procs.items()}
        for proc in procs:
            self._kill(names.get(proc, "-"), proc)
        wait_deadline = time.monotonic() + CLEANUP_KILL_WAIT_SEC
        surviving = 0
        for proc in procs:
            rem = wait_deadline - time.monotonic()
            if proc.poll() is None and rem > 0:
                try:
                    proc.wait(timeout=rem)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is not None:
                self._finalize_exited_process(proc)
            else:
                surviving += 1
        self._host.stop()
        complete = still_spawning == 0 and surviving == 0
        if not complete:
            self._emit(
                f"Antigravity 停机未完成：仍有 {still_spawning} 个拉起中的操作、{surviving} 个尚未退出的子进程"
            )
        return complete

    # ---- 运行状态 ----

    def is_running(self, chat_key: str) -> bool:
        with self._guard:
            return chat_key in self._procs

    def request_cancel(self, chat_key: str, *, wait: bool = True) -> bool:
        chat_key = (chat_key or "").strip()
        with self._guard:
            proc = self._procs.get(chat_key)
            if proc is None and chat_key not in self._open:
                return False
            self._cancelled.add(chat_key)
            turn_events = [event for key, event in self._turn_cancels.values() if key == chat_key]
        for event in turn_events:
            event.set()
        slot = self._gate_slots.get(chat_key)
        event = getattr((slot or {}).get("gate"), "stop_event", None)
        if event is not None:
            event.set()
        if proc is None:
            self._emit(f"已记下停止，Antigravity 这一轮不再继续 chat={chat_key}")
            return True
        if wait:
            self._kill(chat_key, proc)
        else:
            threading.Thread(target=self._kill, args=(chat_key, proc), name="antigravity_cancel", daemon=True).start()
        return True

    def _kill(self, chat_key: str, proc: subprocess.Popen) -> None:
        try:
            kill_tree(proc.pid)
            self._emit(f"已停止 Antigravity 这一轮 chat={chat_key}")
        except Exception as exc:
            self._emit(f"停止 Antigravity 这一轮失败 chat={chat_key}: {exc}")

    # ---- MCP 装配 ----

    def _mcp_servers(
        self,
        workspace: Path,
        token: str,
        caps: Collection[str] | None = None,
        *,
        read_only: bool = False,
    ) -> list[dict[str, Any]]:
        python = console_python(sys.executable)
        entries: list[dict[str, Any]] = [
            _acp_stdio_server(
                BRIDGE_MCP_NAME,
                python,
                [str(SHIM_PATH)],
                {
                    **_UTF8_ENV,
                    "FEISHU_BRIDGE_TOOL_URL": self._host.url,
                    "FEISHU_BRIDGE_TOOL_TOKEN": token,
                },
            )
        ]
        servers = workspace_mcp_specs(
            workspace, enabled=self.config.workspace_mcp, caps=caps, restricted=read_only
        )
        for name, spec in servers.items():
            entries.append(_acp_stdio_server(name, spec["command"], spec["args"], spec["env"]))
        return entries

    def _state_dir(self) -> Path:
        state_dir = ANTIGRAVITY_STATE_DIR.resolve()
        state_dir.mkdir(parents=True, exist_ok=True)
        return state_dir

    def _command(self, binary: Path) -> list[str]:
        cmd = [
            str(binary),
            "acp",
            "--gemini-dir",
            str(self._state_dir()),
            "--cli_dir_name",
            ACP_CLI_DIR_NAME,
            "--include-default-customizations=false",
        ]
        return cmd

    # ---- 一轮 ----

    def send(
        self,
        prompt: str,
        *,
        agent_id: str | None = None,
        name: str | None = None,
        workspace: Path | None = None,
        image_paths: list[str] | None = None,
        chat_key: str | None = None,
        mode: str = "agent",
        model_id: str | None = None,
        gate: Any = None,
        on_progress: Callable[[str], None] | None = None,
        on_bind_workspace: Callable[[str], str] | None = None,
        on_bind_group_default: Callable[[str], str] | None = None,
        on_set_reply_mode: Callable[[str], str] | None = None,
        on_open_topic: Callable[[], str] | None = None,
        on_read_group_history: Callable[..., str] | None = None,
        on_download_history_media: Callable[[Any], str] | None = None,
        on_chat_name: Callable[[], str] | None = None,
        on_bind_chat_agent: Callable[..., str] | None = None,
        on_register_user: Callable[..., str] | None = None,
        on_chat_members: Callable[[], str] | None = None,
        on_get_chat_memory: Callable[[], str] | None = None,
        on_set_chat_memory: Callable[[str], str] | None = None,
        preamble: str | None = None,
        catalog_hint: bool = True,
        tool_names: Collection[str] | None = None,
        effort: str = "",
        fast: str = "",
        caps: Collection[str] | None = None,
        extra_slot: dict[str, Any] | None = None,
        one_shot: bool = False,
        resume_only: bool = False,
        read_only: bool = False,
        read_only_mcp: bool = False,
        inbox: Path | None = None,
        outbox: Path | None = None,
    ) -> dict[str, Any]:
        del name, fast
        from bridge.cursor.tools import _interaction_tools

        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("prompt 不能为空")
        binary = self.binary()
        if binary is None:
            raise RuntimeError("没有找到 agy 命令行。请安装 Antigravity CLI，或把路径写进 config.json 的 antigravity_bin")
        mode = "agent"
        workspace = Path(workspace or self.config.workspace)
        chat_key = (chat_key or "").strip()
        images = [str(path) for path in image_paths or []]
        # 本轮启动时固定代理配置与脱敏清单，避免轮次中途修改全局配置绕过脱敏。
        turn_proxy = str(getattr(self.config, "antigravity_proxy", "") or "")
        turn_no_proxy = str(getattr(self.config, "antigravity_no_proxy", "") or "")
        turn_secrets = tuple(proxy_secret_values(turn_proxy))

        def redact_turn(text: str) -> str:
            return self._redact(text, turn_secrets)

        def safe_progress(summary: str) -> None:
            if on_progress is None:
                return
            on_progress(redact_turn(summary))

        slot: dict[str, Any] = {
            "gate": gate,
            "bind_workspace": on_bind_workspace,
            "bind_group_default": on_bind_group_default,
            "set_reply_mode": on_set_reply_mode,
            "open_topic": on_open_topic,
            "read_group_history": on_read_group_history,
            "download_history_media": on_download_history_media,
            "chat_name": on_chat_name,
            "bind_chat_agent": on_bind_chat_agent,
            "register_user": on_register_user,
            "chat_members": on_chat_members,
            "chat_memory_get": on_get_chat_memory,
            "chat_memory_set": on_set_chat_memory,
        }
        slot.update(extra_slot or {})
        session_id = conversation_of(agent_id)
        if resume_only and not session_id:
            raise ValueError("缺少可继续的原对话")
        started = time.monotonic()
        stop_event = getattr(gate, "stop_event", None)
        turn_cancel_event = threading.Event()
        with self._guard:
            if self._stopping:
                return {
                    "ok": False,
                    "created": not session_id,
                    "agent_id": f"{ANTIGRAVITY_PREFIX}{session_id}" if session_id else "",
                    "run_id": "",
                    "status": "cancelled",
                    "result": "",
                    "saw_output": False,
                    "duration_ms": 0,
                    "workspace": str(workspace),
                    "usage_text": "",
                    "mode": mode,
                    "timed_out": "",
                    "config_applied": False,
                }
            existing_proc = self._procs.get(chat_key) if chat_key else None
            if existing_proc is not None and existing_proc.poll() is None:
                raise RuntimeError("该对话上一轮 Antigravity 进程尚未退出，请稍后再试")
            stale_exited = existing_proc
            if stale_exited is not None:
                self._all_procs.discard(stale_exited)
                self._procs.pop(chat_key, None)
            self._next_turn_id += 1
            turn_id = self._next_turn_id
            self._turn_cancels[turn_id] = (chat_key, turn_cancel_event)
            if chat_key:
                self._open.add(chat_key)
                self._cancelled.discard(chat_key)
                self._gate_slots[chat_key] = slot
        if stale_exited is not None:
            self._close_pipes(stale_exited)

        tools = _interaction_tools(slot, tool_names)
        allowed_bridge_tools = frozenset(tools.keys())
        read_only = read_only or "edit_other_files" not in (caps or ())
        policy = "工作区只读" if read_only else "工作区可修改"
        token: str | None = None
        try:
            token = self._host.open_turn(tools)
            state = TurnState()
            timed_out = ""
            code = 0
            stderr = ""
            cancelled = False
            created = not session_id
            for attempt in (1, 2):
                if attempt > 1:
                    self._host.close_turn(token)
                    token = self._host.open_turn(tools)
                mcp_servers = self._mcp_servers(
                    workspace, token, caps, read_only=read_only or read_only_mcp
                )
                created = not session_id
                cancelled = self._is_turn_cancelled(chat_key, turn_cancel_event, stop_event, consume=True)
                if cancelled:
                    break
                prefix = (preamble or "").strip()
                if catalog_hint and created:
                    prefix = CATALOG_HINT + prefix
                prefix += (
                    "\n本轮 Antigravity 禁用 shell，包括只读命令。不要调用 run_command。"
                    f"{_FILE_TOOLS}如命令被拒，改用这些工具继续，说明无法验证的部分。"
                )
                full_prompt = f"{prefix}\n\n{prompt}" if prefix else prompt
                prompt_blocks = _build_prompt_blocks(full_prompt, images, emit=self._emit)
                cmd = self._command(binary)
                self._emit(
                    f"Antigravity 开始 chat={chat_key or '-'} 方式={'新建' if created else '续接'} "
                    f"策略={policy} 工作区={workspace}",
                    extra_secrets=turn_secrets,
                )
                state, code, stderr, timed_out, resume_missing = self._run_acp_turn(
                    cmd,
                    workspace=workspace,
                    chat_key=chat_key,
                    session_id=session_id,
                    model_id=(model_id or "").strip(),
                    effort=(effort or "").strip().lower(),
                    mcp_servers=mcp_servers,
                    prompt_blocks=prompt_blocks,
                    on_progress=safe_progress if on_progress is not None else None,
                    proxy=turn_proxy,
                    no_proxy=turn_no_proxy,
                    turn_secrets=turn_secrets,
                    turn_cancel_event=turn_cancel_event,
                    stop_event=stop_event,
                    read_only=read_only,
                    inbox=inbox,
                    outbox=outbox,
                    allowed_bridge_tools=allowed_bridge_tools,
                )
                cancelled = self._is_turn_cancelled(chat_key, turn_cancel_event, stop_event, consume=True) or state.cancelled
                if timed_out and state.completed and not state.error:
                    timed_out = ""
                    code = 0
                if cancelled or timed_out:
                    break
                if (
                    not resume_only
                    and attempt == 1
                    and session_id
                    and resume_missing
                    and not state.saw_output
                    and not state.completed
                ):
                    self._emit(
                        f"Antigravity 续不上这条对话，改为新开 session={session_id} {state.error}",
                        extra_secrets=turn_secrets,
                    )
                    session_id = ""
                    continue
                break
            duration_ms = int((time.monotonic() - started) * 1000)
            final_session = state.session_id or session_id
            final_id = f"{ANTIGRAVITY_PREFIX}{final_session}" if final_session else ""
            usage_text = format_usage(state.usage)
            if final_id and usage_text and not one_shot:
                self._last_usage[final_id] = usage_text
            reply = redact_turn(state.reply)
            error_text = redact_turn(state.error)
            if state.denied_actions and not reply:
                state.completed = False
                if state.denied_actions == [_COMMAND_DENIAL]:
                    error_text = error_text or f"{policy}未启用命令工具 run_command，反重力未返回正文。请用内置文件工具检查。"
                else:
                    error_text = error_text or (f"{policy}策略已拒绝不允许的操作：" + "；".join(state.denied_actions))
            if cancelled or timed_out:
                status = "cancelled"
            elif state.completed and not error_text:
                status = "finished"
            else:
                detail = error_text or f"退出码 {code}"
                # stderr 已在流式写入阶段完成脱敏，此处再做一次终态脱敏后才截断，防止跨边界残留后缀。
                tail = redact_turn(stderr).strip()[-STDERR_LOG_TAIL_CHARS:]
                if tail:
                    self._emit(
                        f"Antigravity 运行失败 chat={chat_key or '-'} 退出码={code} stderr: {tail}",
                        extra_secrets=turn_secrets,
                    )
                    if not error_text:
                        detail += "，详情见飞书桥日志"
                if not reply:
                    raise RuntimeError(redact_turn(f"Antigravity 运行失败: {detail}"))
                status = "error"
                reply = redact_turn(f"{reply.rstrip()}\n\nAntigravity 运行失败: {detail}")
            self._emit(
                f"Antigravity 运行完成 agent_id={final_id} status={status} duration_ms={duration_ms}",
                extra_secrets=turn_secrets,
            )
            return {
                "ok": status == "finished",
                "created": created,
                "agent_id": final_id,
                "run_id": "",
                "status": status,
                "result": reply,
                "saw_output": bool(reply),
                "duration_ms": duration_ms,
                "workspace": str(workspace),
                "usage_text": usage_text,
                "mode": mode,
                "timed_out": redact_turn(timed_out),
                "config_applied": state.config_applied,
            }
        finally:
            if token is not None:
                self._host.close_turn(token)
            with self._guard:
                self._turn_cancels.pop(turn_id, None)
                if chat_key:
                    self._open.discard(chat_key)
                    self._cancelled.discard(chat_key)
                    if self._gate_slots.get(chat_key) is slot:
                        self._gate_slots.pop(chat_key, None)

    def _is_turn_cancelled(
        self,
        chat_key: str,
        turn_cancel_event: threading.Event | None,
        stop_event: Any,
        *,
        consume: bool = False,
    ) -> bool:
        with self._guard:
            stopping = self._stopping
            key_cancelled = bool(chat_key and chat_key in self._cancelled)
            if consume and key_cancelled:
                self._cancelled.discard(chat_key)
        return (
            stopping
            or key_cancelled
            or bool(turn_cancel_event is not None and turn_cancel_event.is_set())
            or bool(stop_event is not None and stop_event.is_set())
        )

    def _run_acp_turn(
        self,
        cmd: list[str],
        *,
        workspace: Path,
        chat_key: str,
        session_id: str,
        model_id: str,
        effort: str,
        mcp_servers: list[dict[str, Any]],
        prompt_blocks: list[dict[str, Any]],
        on_progress: Callable[[str], None] | None,
        proxy: str = "",
        no_proxy: str = "",
        turn_secrets: Collection[str] = (),
        turn_cancel_event: threading.Event | None = None,
        stop_event: Any = None,
        read_only: bool = True,
        inbox: Path | None = None,
        outbox: Path | None = None,
        allowed_bridge_tools: Collection[str] = (),
    ) -> tuple[TurnState, int, str, str, bool]:
        state = TurnState(session_id=session_id)
        flags = 0
        if os.name == "nt":
            flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) | int(
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        env = antigravity_environment(os.environ, proxy=proxy, no_proxy=no_proxy)
        with self._cond:
            if (
                self._stopping
                or bool(chat_key and chat_key in self._cancelled)
                or bool(turn_cancel_event is not None and turn_cancel_event.is_set())
                or bool(stop_event is not None and stop_event.is_set())
            ):
                state.cancelled = True
                return state, 0, "", "", False
            self._spawning += 1

        proc: subprocess.Popen | None = None
        early_stop = False
        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(workspace),
                creationflags=flags,
            )
        finally:
            with self._cond:
                if proc is not None:
                    self._all_procs.add(proc)
                    if chat_key:
                        self._procs[chat_key] = proc
                self._spawning -= 1
                self._cond.notify_all()
                if proc is not None:
                    early_stop = (
                        self._stopping
                        or bool(chat_key and chat_key in self._cancelled)
                        or bool(turn_cancel_event is not None and turn_cancel_event.is_set())
                        or bool(stop_event is not None and stop_event.is_set())
                    )
        assert proc is not None
        if early_stop:
            state.cancelled = True
            self._kill(chat_key or "-", proc)
            code = self._cleanup_process(proc, chat_key, graceful=False)
            return state, code, "", "", False

        turn_begun = time.monotonic()
        activity = {"at": turn_begun, "timed_out": ""}
        stderr_redactor = _StreamingStderrRedactor(self._current_proxy_secrets(turn_secrets), limit=STDERR_TAIL_BYTES)
        pending_line = bytearray()
        outbound = bytearray()
        done = threading.Event()
        killed = {"done": False}
        kill_lock = threading.Lock()
        resume_missing = False

        def kill_once() -> None:
            with kill_lock:
                if killed["done"]:
                    return
                killed["done"] = True
            self._kill(chat_key or "-", proc)

        def watchdog() -> None:
            while not done.wait(WATCHDOG_TICK_SEC):
                if proc.poll() is not None:
                    return
                now = time.monotonic()
                if now - activity["at"] > TURN_IDLE_LIMIT_SEC:
                    activity["timed_out"] = f"超过 {TURN_IDLE_LIMIT_SEC // 60} 分钟没有任何进展"
                elif now - turn_begun > TURN_MAX_SEC:
                    activity["timed_out"] = f"这一轮超过 {TURN_MAX_SEC // 3600} 小时"
                else:
                    continue
                kill_once()
                return

        watch = threading.Thread(target=watchdog, name="antigravity_watchdog", daemon=True)
        watch.start()
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        def queue_json(payload: dict[str, Any]) -> None:
            outbound.extend((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))

        def flush_outbound() -> bool:
            if not outbound or proc.stdin.closed:
                return False
            try:
                written = os.write(proc.stdin.fileno(), outbound[:PIPE_CHUNK])
            except BlockingIOError:
                return False
            except OSError:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                outbound.clear()
                return False
            if written:
                del outbound[:written]
                return True
            return False

        def on_agent_request(msg: dict[str, Any]) -> None:
            _handle_agent_request(
                msg,
                queue_json,
                read_only=read_only,
                workspace=workspace,
                inbox=inbox,
                outbox=outbox,
                allowed_servers={server["name"] for server in mcp_servers if server["name"] != BRIDGE_MCP_NAME},
                allowed_bridge_tools=allowed_bridge_tools,
                state=state,
                emit=lambda text: self._emit(text, extra_secrets=turn_secrets),
            )

        def pump_once(*, collect_updates: bool) -> tuple[list[dict[str, Any]], bool]:
            progressed = flush_outbound()
            stdout = _read_pipe(proc.stdout, PIPE_CHUNK)
            stderr = _read_pipe(proc.stderr, PIPE_CHUNK)
            if stderr:
                stderr_redactor.feed(stderr)
                progressed = True
            messages: list[dict[str, Any]] = []
            if stdout:
                progressed = True
                pending_line.extend(stdout)
                if b"\n" in stdout:
                    lines = pending_line.split(b"\n")
                    pending_line.clear()
                    pending_line.extend(lines.pop())
                    progress = ""
                    for raw_line in lines:
                        msg = parse_line(raw_line.decode("utf-8", "replace"))
                        if msg is None:
                            continue
                        activity["at"] = time.monotonic()
                        if "id" in msg and "method" in msg:
                            on_agent_request(msg)
                        elif msg.get("method") == "session/update":
                            if collect_updates:
                                params = msg.get("params") or {}
                                progress = apply_update(state, params.get("update")) or progress
                        else:
                            messages.append(msg)
                    if progress and on_progress is not None and proc.poll() is None:
                        if progress == "正在运行命令":
                            progress = "命令工具未启用"
                        try:
                            on_progress(progress)
                        except Exception as exc:
                            self._emit(f"更新进度失败: {exc}", extra_secrets=turn_secrets)
            return messages, progressed

        def call_rpc(
            req_id: int,
            method: str,
            params: dict[str, Any],
            *,
            collect_updates: bool = False,
            timeout_sec: float | None = None,
            phase_label: str = "",
        ) -> dict[str, Any] | None:
            queue_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            rpc_started = time.monotonic()
            while True:
                if self._is_turn_cancelled(chat_key, turn_cancel_event, stop_event):
                    state.cancelled = True
                    kill_once()
                    return None
                if activity["timed_out"]:
                    kill_once()
                    return None
                now = time.monotonic()
                if timeout_sec is not None and (now - rpc_started) > timeout_sec:
                    activity["timed_out"] = f"Antigravity {phase_label or method} 超时（超过 {int(timeout_sec)} 秒）"
                    kill_once()
                    return None
                if now - activity["at"] > TURN_IDLE_LIMIT_SEC:
                    activity["timed_out"] = f"超过 {TURN_IDLE_LIMIT_SEC // 60} 分钟没有任何进展"
                    kill_once()
                    return None
                if now - turn_begun > TURN_MAX_SEC:
                    activity["timed_out"] = f"这一轮超过 {TURN_MAX_SEC // 3600} 小时"
                    kill_once()
                    return None

                messages, progressed = pump_once(collect_updates=collect_updates)
                for msg in messages:
                    if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                        return msg
                if proc.poll() is not None:
                    tail_out = _remaining_output(proc.stdout)
                    stderr_redactor.feed(_remaining_output(proc.stderr))
                    if tail_out:
                        pending_line.extend(tail_out)
                    for raw_line in pending_line.split(b"\n"):
                        msg = parse_line(raw_line.decode("utf-8", "replace"))
                        if msg is None:
                            continue
                        if collect_updates and msg.get("method") == "session/update":
                            apply_update(state, (msg.get("params") or {}).get("update"))
                        elif msg.get("id") == req_id and ("result" in msg or "error" in msg):
                            return msg
                    pending_line.clear()
                    return None
                if not progressed:
                    time.sleep(PIPE_POLL_SEC)

        code = 0
        try:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                os.set_blocking(stream.fileno(), False)
            req_id = 1
            init_resp = call_rpc(
                req_id,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "feishu-bridge", "version": "1"},
                },
                timeout_sec=HANDSHAKE_TIMEOUT_SEC,
                phase_label="初始化",
            )
            req_id += 1
            if init_resp is None or "error" in init_resp:
                if not state.cancelled and not activity["timed_out"]:
                    state.error = _rpc_error_text((init_resp or {}).get("error")) if init_resp else "Antigravity 初始化未返回"
            else:
                if session_id:
                    sess_resp = call_rpc(
                        req_id,
                        "session/load",
                        {"sessionId": session_id, "cwd": str(workspace), "mcpServers": mcp_servers},
                        timeout_sec=SESSION_OPEN_TIMEOUT_SEC,
                        phase_label="加载会话",
                    )
                else:
                    sess_resp = call_rpc(
                        req_id,
                        "session/new",
                        {"cwd": str(workspace), "mcpServers": mcp_servers},
                        timeout_sec=SESSION_OPEN_TIMEOUT_SEC,
                        phase_label="建立会话",
                    )
                req_id += 1
                if sess_resp is None or "error" in sess_resp:
                    err = (sess_resp or {}).get("error")
                    if session_id and _is_resume_not_found(err, session_id=session_id):
                        resume_missing = True
                    if not state.cancelled and not activity["timed_out"]:
                        state.error = _rpc_error_text(err) if sess_resp else "Antigravity 会话建立失败"
                else:
                    sess_result = sess_resp.get("result") or {}
                    available_models = (sess_result.get("models") or {}).get("availableModels")
                    if isinstance(available_models, list) and available_models:
                        record_models(
                            None,
                            available_models,
                            binary=cmd[0] if cmd else None,
                            proxy=proxy,
                            no_proxy=no_proxy,
                        )
                        self._notify_models_updated()
                    active_id = str(sess_result.get("sessionId") or session_id).strip()
                    state.session_id = active_id
                    if not active_id:
                        state.error = "Antigravity 未返回会话编号"
                    else:
                        req_id, cfg_err = _configure_session(
                            call_rpc,
                            req_id,
                            active_id,
                            sess_result,
                            model_id=model_id,
                            effort=effort,
                        )
                        if cfg_err:
                            if not state.cancelled and not activity["timed_out"]:
                                state.error = cfg_err
                        elif not state.cancelled and not activity["timed_out"]:
                            state.config_applied = True
                            if on_progress is not None and proc.poll() is None:
                                try:
                                    on_progress("正在处理")
                                except Exception as exc:
                                    self._emit(f"更新进度失败: {exc}", extra_secrets=turn_secrets)
                            _prompt_session(
                                call_rpc, req_id, active_id, prompt_blocks, state=state, read_only=read_only,
                            )
        except OSError as exc:
            state.error = state.error or f"读取 Antigravity 进程管道失败（errno={exc.errno}）"
        finally:
            done.set()
            graceful = not (state.cancelled or activity["timed_out"] or state.error)
            code = self._cleanup_process(proc, chat_key, graceful=graceful)
            watch.join(timeout=WATCHDOG_JOIN_TIMEOUT_SEC)
        return state, code, stderr_redactor.finish(), str(activity["timed_out"]), resume_missing

    def _close_pipes(self, proc: subprocess.Popen) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass

    def _finalize_exited_process(self, proc: subprocess.Popen, chat_key: str = "") -> None:
        """统一移除已退出进程的全局/会话登记并关闭全部管道。"""
        with self._guard:
            self._all_procs.discard(proc)
            if chat_key and self._procs.get(chat_key) is proc:
                self._procs.pop(chat_key, None)
            else:
                for key, item in list(self._procs.items()):
                    if item is proc:
                        self._procs.pop(key, None)
        self._close_pipes(proc)

    def _reap_surviving_process(self, proc: subprocess.Popen, chat_key: str) -> None:
        for _ in range(REAP_RETRY_COUNT):
            if proc.poll() is not None:
                break
            try:
                kill_tree(proc.pid)
            except Exception:
                pass
            try:
                proc.wait(timeout=REAP_RETRY_INTERVAL_SEC)
                break
            except subprocess.TimeoutExpired:
                continue
        if proc.poll() is not None:
            self._finalize_exited_process(proc, chat_key)

    def _cleanup_process(self, proc: subprocess.Popen, chat_key: str, *, graceful: bool) -> int:
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            if graceful:
                try:
                    proc.wait(timeout=CLEANUP_GRACE_SEC)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                try:
                    kill_tree(proc.pid)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=CLEANUP_KILL_WAIT_SEC)
                except subprocess.TimeoutExpired:
                    pass
        if proc.poll() is None:
            # 进程仍在存活：同时保留全局登记与会话占用，防止同一会话并发重入，并转后台继续回收。
            self._emit(
                f"Antigravity 进程清理失败，仍在存活 pid={proc.pid} chat={chat_key or '-'}，已保留登记并转后台继续回收"
            )
            threading.Thread(
                target=self._reap_surviving_process,
                args=(proc, chat_key),
                name="antigravity_reap",
                daemon=True,
            ).start()
        else:
            self._finalize_exited_process(proc, chat_key)
        return 0 if proc.returncode is None else int(proc.returncode)

    # ---- 其它和 Cursor / Codex 后端同名的方法 ----

    def list_model_lines(self) -> list[str]:
        lines: list[str] = []
        for item in list_models(self.config):
            if item["name"] and item["name"] != item["id"]:
                lines.append(f"{item['id']}  {item['name']}")
            else:
                lines.append(item["id"])
        return lines

    def usage_text(self, agent_id: str, workspace: Path | None = None) -> str:
        del workspace
        return self._last_usage.get(str(agent_id or ""), "") or "Antigravity 这条对话还没有记下用量。跑完一轮后再看。"

    def reload_agent(self, agent_id: str, workspace: Path | None = None) -> None:
        # 每一轮都是新进程，规则和 MCP 本来就每轮重读，没有要重载的东西。
        del agent_id, workspace

    def list_transcript(self, agent_id: str, workspace: Path | None = None) -> list[dict[str, Any]]:
        del agent_id, workspace
        return []

    def delete(self, agent_id: str) -> str:
        """桥这边不再续这条对话。agy 自己存的记录留在本机，不去删。"""
        self._last_usage.pop(str(agent_id or ""), None)
        return str(agent_id or "")


def _handle_agent_request(
    msg: dict[str, Any],
    queue_json: Callable[[dict[str, Any]], None],
    *,
    read_only: bool = True,
    inbox: Path | None = None,
    outbox: Path | None = None,
    allowed_servers: Collection[str] = (),
    workspace: Path | None = None,
    allowed_bridge_tools: Collection[str] = (),
    state: TurnState | None = None,
    emit: LogFn | None = None,
) -> None:
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "session/request_permission":
        allowed, reason = _decide_permission(
            params,
            workspace=workspace or Path.cwd(),
            inbox=inbox,
            outbox=outbox,
            allowed_bridge_tools=allowed_bridge_tools,
            allowed_servers=allowed_servers,
            read_only=read_only,
        )
        option_id = _pick_permission_option(params, allow=allowed)
        if allowed and option_id is None:
            allowed = False
            reason = "缺少安全的单次许可选项"
            option_id = _pick_permission_option(params, allow=False)
        if not allowed:
            if state is not None and reason and reason not in state.denied_actions:
                state.denied_actions.append(reason)
            if emit is not None:
                emit(f"Antigravity 已拒绝请求：{reason}")
        outcome: dict[str, Any] = (
            {"outcome": "selected", "optionId": option_id} if option_id else {"outcome": "cancelled"}
        )
        queue_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
        return
    queue_json(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
        }
    )


def _prompt_session(
    call_rpc: Callable[..., dict[str, Any] | None],
    req_id: int,
    session_id: str,
    prompt_blocks: list[dict[str, Any]],
    *,
    state: TurnState,
    read_only: bool,
) -> None:
    """只读检查仅因命令被拒而空答时，在同一个 ACP 会话补问一次，不重放原任务。"""
    for attempt in range(2):
        response = call_rpc(
            req_id + attempt,
            "session/prompt",
            {"sessionId": session_id, "prompt": prompt_blocks},
            collect_updates=True,
        )
        if response is None:
            return
        if "error" in response:
            state.error = _rpc_error_text(response.get("error"))
            return
        apply_prompt_result(state, response.get("result"))
        if (
            attempt or read_only is not True or not state.completed or state.error or state.cancelled
            or state.reply or state.denied_actions != [_COMMAND_DENIAL]
        ):
            return
        # 保留拒绝记录，使再次空答仍由 send 报错。取消和超时由 call_rpc 在发送前检查。
        state.completed = False
        prompt_blocks = [{
            "type": "text",
            "text": (
                "刚才的命令未执行。请继续上一条只读任务，沿用原有限制，不要调用 run_command 或其他命令。"
                f"{_FILE_TOOLS}无法读取时请依据已有材料给出结论并说明限制。"
            ),
        }]


def _configure_session(
    call_rpc: Callable[..., dict[str, Any] | None],
    req_id: int,
    session_id: str,
    sess_result: dict[str, Any],
    *,
    model_id: str,
    effort: str,
) -> tuple[int, str]:
    available_models = {
        str(item.get("modelId") or "").strip()
        for item in ((sess_result.get("models") or {}).get("availableModels") or [])
        if isinstance(item, dict) and item.get("modelId")
    }
    config_models: set[str] = set()
    for opt in sess_result.get("configOptions") or []:
        if isinstance(opt, dict) and opt.get("id") == "model":
            for choice in opt.get("options") or []:
                if isinstance(choice, dict) and choice.get("value"):
                    config_models.add(str(choice["value"]).strip())
    if model_id:
        if model_id in config_models and model_id not in available_models:
            resp = call_rpc(
                req_id,
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": model_id},
                timeout_sec=HANDSHAKE_TIMEOUT_SEC,
                phase_label="设置模型",
            )
        else:
            resp = call_rpc(
                req_id,
                "session/set_model",
                {"sessionId": session_id, "modelId": model_id},
                timeout_sec=HANDSHAKE_TIMEOUT_SEC,
                phase_label="设置模型",
            )
        req_id += 1
        if resp is None or "error" in resp:
            return req_id, _rpc_error_text((resp or {}).get("error")) if resp else "设置 Antigravity 模型失败"
    if effort:
        resp = call_rpc(
            req_id,
            "session/set_config_option",
            {"sessionId": session_id, "configId": "thought_level", "value": effort},
            timeout_sec=HANDSHAKE_TIMEOUT_SEC,
            phase_label="设置思考强度",
        )
        req_id += 1
        if resp is None or "error" in resp:
            return req_id, _rpc_error_text((resp or {}).get("error")) if resp else "设置 Antigravity 思考强度失败"
    return req_id, ""
