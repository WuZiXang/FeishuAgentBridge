from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bridge.paths import (
    API_KEY_FILE,
    CONFIG_PATH,
    SECRETS_PATH,
)

DEFAULT_ALIASES = ("默认工作区", "默认", "default")
_REQUIRED_CONFIG_KEYS = ("workspace", "owner_open_ids", "default_backend", "bot_name")


BACKENDS = ("cursor", "codex", "antigravity")
BACKEND_LABELS = {"cursor": "Cursor", "codex": "Codex", "antigravity": "Antigravity"}
CODEX_EFFORT_CHOICES = ("low", "medium", "high", "xhigh", "max", "ultra")
ANTIGRAVITY_EFFORT_CHOICES = ("low", "medium", "high", "xhigh", "max")
CODEX_EFFORTS = frozenset(CODEX_EFFORT_CHOICES)
ANTIGRAVITY_EFFORTS = frozenset(ANTIGRAVITY_EFFORT_CHOICES)
EFFORT_BACKENDS = frozenset({"codex", "antigravity"})
AGENT_ID_PREFIXES = (
    ("codex:", "codex"),
    ("antigravity:", "antigravity"),
)


def backend_of_agent(agent_id: str | None) -> str:
    """按对话号前缀判断所属后端。未带已知前缀的一律归 Cursor。"""
    raw = str(agent_id or "")
    for prefix, backend in AGENT_ID_PREFIXES:
        if raw.startswith(prefix):
            return backend
    return "cursor"


def normalize_proxy_url(raw: object) -> str:
    """校验可选代理地址（如 http://192.0.2.10:8888）。空串表示不使用代理。"""
    from urllib.parse import urlsplit

    value = str(raw or "").strip()
    if not value:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("代理地址不能包含空白或控制字符")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("代理地址格式无效（请检查协议、主机名与端口）") from None
    if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
        raise ValueError("代理地址须为 http/https/socks5/socks5h URL，且包含主机名")
    if parsed.query or parsed.fragment or (parsed.path not in {"", "/"}):
        raise ValueError("代理地址不能包含路径、查询串或片段")
    if port is None:
        raise ValueError("代理地址须包含端口号")
    return value.rstrip("/")


def mask_proxy_url(proxy_url: str) -> str:
    """隐藏代理地址里的密码，用于日志和窗口展示。"""
    from urllib.parse import urlsplit

    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        port_num = parsed.port
    except ValueError:
        return "***"
    if not parsed.username and not parsed.password:
        return raw
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{port_num}" if port_num is not None else ""
    return f"{parsed.scheme}://***@{host}{port}"


def proxy_secret_values(proxy_url: str) -> list[str]:
    """提取代理 URL 中需要脱敏的凭证片段（按长度降序，不含短用户名误伤）。"""
    from urllib.parse import unquote, urlsplit

    raw = (proxy_url or "").strip()
    if not raw:
        return []
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return []
    found: set[str] = set()
    has_creds = bool(parsed.username or parsed.password)
    if has_creds:
        found.add(raw)
        found.add(raw.rstrip("/"))
        netloc_userinfo = parsed.netloc.rsplit("@", 1)[0] if "@" in parsed.netloc else ""
        if netloc_userinfo:
            found.add(netloc_userinfo)
            found.add(netloc_userinfo + "@")
            decoded_ui = unquote(netloc_userinfo)
            if decoded_ui:
                found.add(decoded_ui)
                found.add(decoded_ui + "@")
    if parsed.password:
        found.add(parsed.password)
        decoded_pw = unquote(parsed.password)
        if decoded_pw:
            found.add(decoded_pw)
        if parsed.username:
            found.add(f"{parsed.username}:{parsed.password}")
            found.add(f"{unquote(parsed.username)}:{decoded_pw}")
    elif parsed.username and len(parsed.username) >= 8:
        found.add(parsed.username)
        decoded_user = unquote(parsed.username)
        if len(decoded_user) >= 8:
            found.add(decoded_user)
    return sorted((item for item in found if item), key=len, reverse=True)


def normalize_backend(raw: Any) -> str:
    """认不出来的一律当成 cursor，老配置和老数据不用改。"""
    value = str(raw or "").strip().lower()
    return value if value in BACKENDS else "cursor"


def backend_label(raw: Any) -> str:
    """飞书文案里的后端名字。认不出的按 Cursor。"""
    return BACKEND_LABELS[normalize_backend(raw)]


def normalize_fast(raw: object) -> str:
    value = str(raw).strip().lower()
    return value if value in {"true", "false"} else ""


def normalize_codex_fast(raw: object) -> str:
    """沿用旧 Fast 配置键；空串跟随全局，新增 ultrafast 档位。"""
    value = str(raw).strip().lower()
    value = {"standard": "false", "fast": "true"}.get(value, value)
    return value if value in {"true", "false", "ultrafast"} else ""


def codex_fast_setting(raw: object) -> bool | str:
    value = normalize_codex_fast(raw)
    return "ultrafast" if value == "ultrafast" else value == "true"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"JSON 损坏: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"JSON 必须是对象: {path}")
    return data


def write_text_atomic(path: Path, text: str, *, require_replace: bool = False) -> None:
    """先写同目录临时文件再替换。必须原子替换的调用方在文件持续被占用时收到异常。"""
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if require_replace and attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
        # 目标被别的进程占着、一直换不过去时，退回直接写，不丢这次内容。
        path.write_text(text, encoding="utf-8")
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _write_json(path: Path, data: dict[str, Any]) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


@dataclass
class AppConfig:
    workspace: Path = field(default_factory=Path)
    model_id: str = ""
    model_params: dict[str, str] = field(default_factory=dict)
    new_chat_command: str = ""
    bridge_timeout_sec: float = 0
    owner_open_ids: list[str] = field(default_factory=list)
    enabled_backends: list[str] = field(default_factory=list)
    allowed_chat_ids: list[str] = field(default_factory=list)
    workspace_mcp: bool = False
    allow_svn_commit: bool = False
    app_id: str = ""
    app_secret: str = field(default="", repr=False)
    cursor_api_key: str = field(default="", repr=False)
    local_api_host: str = ""
    local_api_port: int = 0
    bot_name: str = ""
    # 没有单独绑定的群和单聊用哪个后端：cursor、codex 或 antigravity。
    default_backend: str = "cursor"
    # Codex 后端的默认模型和思考强度。空着就用 codex 自己的默认。
    codex_model: str = ""
    codex_effort: str = ""
    # codex 命令行的路径。空着就自动找（PATH、桌面版自带的那一份）。
    codex_bin: str = ""
    # 保留旧键兼容已有配置：false=标准，true=Fast，"ultrafast"=Ultrafast。
    codex_fast: bool | str = False
    cursor_fast: str = ""
    # Antigravity 后端配置：默认模型、思考强度、agy 命令行路径，以及仅作用于 agy 子进程的代理。
    antigravity_model: str = ""
    antigravity_effort: str = ""
    antigravity_bin: str = ""
    antigravity_proxy: str = field(default="", repr=False)
    antigravity_no_proxy: str = ""

    def validate_for_start(self) -> None:
        if not self.owner_open_ids:
            raise RuntimeError("请先填写管理员 open_id")
        if not self.app_id.startswith("cli_"):
            raise RuntimeError("请填写正确的飞书 app_id")
        if not self.app_id or not self.app_secret:
            raise RuntimeError(f"缺少飞书 app_id / app_secret，请填写 {SECRETS_PATH}")
        if self.default_backend not in self.enabled_backends:
            raise RuntimeError("默认后端必须在 enabled_backends 中")
        if "cursor" in self.enabled_backends and not self.model_id:
            raise RuntimeError("启用 Cursor 需要填写 model_id")
        if "cursor" in self.enabled_backends and not self.cursor_api_key:
            raise RuntimeError(
                f"缺少 Cursor API Key。请设置环境变量 CURSOR_API_KEY，或写入 {API_KEY_FILE}"
            )
        if not allowed_workspace_location(self.workspace):
            raise RuntimeError("工作区与桥目录不能互相包含")
        if not self.workspace.is_dir():
            raise RuntimeError(f"工作区不存在: {self.workspace}")

    def save_user_settings(self) -> None:
        """只写回窗口里能改的几项，config.json 里的其它键和顺序原样保留。"""
        data = _read_json(CONFIG_PATH)
        data["workspace"] = str(self.workspace)
        data["model_id"] = self.model_id
        data["default_backend"] = self.default_backend
        data["codex_model"] = self.codex_model
        data["codex_effort"] = self.codex_effort
        data["codex_fast"] = codex_fast_setting(self.codex_fast)
        data["cursor_fast"] = self.cursor_fast
        data["antigravity_model"] = self.antigravity_model
        data["antigravity_effort"] = self.antigravity_effort
        data["antigravity_proxy"] = self.antigravity_proxy
        _write_json(CONFIG_PATH, data)

    def is_owner(self, open_id: str | None) -> bool:
        key = (open_id or "").strip()
        return bool(key) and key in self.owner_open_ids


def _workspace_alias_key(text: str) -> str:
    return (
        (text or "")
        .strip()
        .lower()
        .replace(" ", "")
        .replace("_", "")
        .replace("-", "")
    )


def is_preset_workspace(text: str) -> bool:
    key = _workspace_alias_key(clean_workspace_target(text))
    return any(key == _workspace_alias_key(alias) for group, _ in workspace_presets() for alias in group)


def clean_workspace_target(text: str) -> str:
    return (text or "").strip().strip("\"'“”「」").rstrip("。.!！,，;；")


def _require_config(data: dict[str, Any], key: str) -> Any:
    if key not in data or data[key] is None or data[key] == "" or data[key] == []:
        raise RuntimeError(f"config.json 缺少 {key}，请填写 {CONFIG_PATH}")
    return data[key]


def _workspace_path(value: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("工作区应填写已存在的目录")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        path = CONFIG_PATH.parent / path
    return path.resolve()


def allowed_workspace_location(path: Path) -> bool:
    root = CONFIG_PATH.parent.resolve()
    target = path.resolve()
    if root.is_relative_to(target):
        return False
    return not target.is_relative_to(root)


def workspace_presets(raw: dict[str, Any] | None = None) -> tuple[tuple[tuple[str, ...], Path], ...]:
    data = raw if raw is not None else _read_json(CONFIG_PATH)
    default = _workspace_path(_require_config(data, "workspace"))
    if not allowed_workspace_location(default):
        raise ValueError("请选择与桥目录互不包含的独立工作区")
    presets = [(DEFAULT_ALIASES, default)]
    keys = {_workspace_alias_key(key) for key in DEFAULT_ALIASES}
    extra = data.get("extra_workspaces", {})
    if not isinstance(extra, dict):
        raise ValueError("extra_workspaces 应为名称到目录的映射")
    for alias, value in extra.items():
        key = _workspace_alias_key(alias)
        if not key or key in keys or any(char in alias for char in "\\/:"):
            raise ValueError("工作区别名为空、重复或包含路径分隔符")
        keys.add(key)
        target = _workspace_path(value)
        if not allowed_workspace_location(target):
            raise ValueError("工作区与桥目录不能互相包含")
        presets.append(((alias,), target))
    return tuple(presets)


def workspace_label(path: Path | str) -> str:
    raw = Path(path)
    try:
        resolved = raw.resolve()
    except OSError:
        resolved = raw
    for aliases, preset in workspace_presets():
        try:
            same = resolved == Path(preset).resolve()
        except OSError:
            same = raw == Path(preset)
        if same:
            return aliases[0]
    return str(raw)


# 整句只是在换目录。工作区 / 工作目录都算。
_SWITCH_QUALIFIER = r"(?:这个|当前|本条|这条)?(?:对话|话题)?的?"
_SWITCH_ONLY_RE = re.compile(
    r"^(?:请)?(?:帮我)?"
    r"(?:"
    r"把"
    + _SWITCH_QUALIFIER
    + r"(?P<kind>工作区|工作目录)"
    r"(?:重新)?(?:绑定|切换|切|换|改)(?:一下)?(?:到|为|成)"
    r"|(?:重新)?(?:绑定|切换)(?:一下)?\s*"
    + _SWITCH_QUALIFIER
    + r"\s*(?P<kind2>工作区|工作目录)\s*(?:到|为|成)"
    r"|切(?:换)?到"
    r")"
    r"\s*(?P<target>.+?)\s*$"
)


def workspace_switch_request(text: str) -> str | None:
    """整句只是换目录时返回目标原文。后面还有要办的事则返回 None。"""
    raw = (text or "").strip().strip("。.!！?？")
    matched = _SWITCH_ONLY_RE.match(raw)
    if not matched:
        return None
    target = (matched.group("target") or "").strip()
    if not target or re.search(r"[，,。；;！!？?\n]", target):
        return None
    explicit = bool(matched.group("kind") or matched.group("kind2"))
    if explicit or resolve_workspace_target(target) is not None:
        return target
    return None


def resolve_workspace_target(text: str) -> Path | None:
    """远程切换只接受管理员已在本机列出的工作区。"""
    cleaned = clean_workspace_target(text)
    if not cleaned:
        return None
    key = _workspace_alias_key(cleaned)
    presets = workspace_presets()
    for aliases, path in presets:
        if key in {_workspace_alias_key(alias) for alias in aliases}:
            return path if path.is_dir() else None
    candidate = Path(cleaned)
    if candidate.is_absolute() and not candidate.drive.startswith("\\\\"):
        for _, path in presets:
            if candidate == path and path.is_dir():
                return path
    return None


def workspace_unknown_text(raw: str) -> str:
    return "工作区未授权或不存在。可以发送「重新绑定工作区到默认」，其他目录需要管理员配置。"


def workspace_status_text(current: Path | str, default: Path | str, *, bound: bool) -> str:
    current_path = Path(current)
    default_path = Path(default)
    state = "这个对话已绑定" if bound else "这个对话还没绑定，下一条留言会使用默认"
    lines = [
        f"{state}：{workspace_label(current_path)}",
        str(current_path),
        f"新对话默认：{workspace_label(default_path)}（{default_path}）",
        "只改这个对话：重新绑定工作区到默认工作区",
        "也可以指定管理员已配置的工作区别名。",
        "其它对话和新对话不会跟着变。",
    ]
    return "\n".join(lines)


def load_api_key(secrets: dict[str, Any] | None = None) -> str:
    env_key = (os.environ.get("CURSOR_API_KEY") or "").strip()
    if env_key:
        return env_key
    if API_KEY_FILE.is_file():
        key = API_KEY_FILE.read_text(encoding="utf-8").strip()
        if key:
            return key
    if secrets:
        key = str(secrets.get("cursor_api_key") or "").strip()
        if key:
            return key
    return ""


def load_config() -> AppConfig:
    raw = {**_read_json(CONFIG_PATH)}
    missing = [key for key in _REQUIRED_CONFIG_KEYS if key not in raw or raw[key] in (None, "", [])]
    if missing:
        raise RuntimeError(f"config.json 缺少 {', '.join(missing)}，请填写 {CONFIG_PATH}")
    secrets = _read_json(SECRETS_PATH)
    workspace = workspace_presets(raw)[0][1]
    params = raw.get("model_params", {})
    if not isinstance(params, dict):
        raise RuntimeError("model_params 必须是对象")
    for key in ("workspace_mcp", "allow_svn_commit"):
        if not isinstance(raw.get(key, False), bool):
            raise RuntimeError(f"{key} 必须为布尔值")
    def ids(key: str, prefix: str) -> list[str]:
        values = raw.get(key, [])
        if not isinstance(values, list) or not all(
            isinstance(v, str) and re.fullmatch(prefix + r"[a-zA-Z0-9_-]+", v) for v in values
        ):
            raise RuntimeError(f"{key} 应为以 {prefix} 开头的 ID 数组")
        return values

    owners = ids("owner_open_ids", "ou_")
    allowed = ids("allowed_chat_ids", "oc_")
    enabled = raw.get("enabled_backends", [raw["default_backend"]])
    if (not isinstance(enabled, list) or not enabled or any(v not in BACKENDS for v in enabled)
            or raw["default_backend"] not in enabled):
        raise RuntimeError("enabled_backends 必须是有效的后端列表并包含默认后端")
    model_id = str(raw.get("model_id") or "").strip()
    bot_name = str(raw.get("bot_name") or "").strip()
    if not bot_name:
        raise RuntimeError(f"config.json 缺少 bot_name，请填写 {CONFIG_PATH}")
    if len(bot_name) > 40:
        raise RuntimeError(f"config.json 的 bot_name 最多 40 个字：{CONFIG_PATH}")
    try:
        api_port = int(raw.get("local_api_port") or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"config.json 的 local_api_port 必须是端口号：{CONFIG_PATH}") from exc
    try:
        antigravity_proxy = normalize_proxy_url(raw.get("antigravity_proxy"))
    except ValueError as exc:
        raise RuntimeError(f"config.json 的 antigravity_proxy 无效（{exc}）：{CONFIG_PATH}") from exc
    antigravity_effort = str(raw.get("antigravity_effort") or "").strip().lower()
    if antigravity_effort and antigravity_effort not in ANTIGRAVITY_EFFORTS:
        raise RuntimeError(
            f"config.json 的 antigravity_effort 无效（须为 low/medium/high/xhigh/max 或留空）：{CONFIG_PATH}"
        )
    loaded = AppConfig(
        workspace=workspace,
        model_id=model_id,
        model_params={str(k): str(v) for k, v in params.items()},
        new_chat_command=str(raw.get("new_chat_command", "/newchat")),
        bridge_timeout_sec=float(raw.get("bridge_timeout_sec", 90)),
        owner_open_ids=owners,
        enabled_backends=enabled,
        allowed_chat_ids=allowed,
        workspace_mcp=raw.get("workspace_mcp", False),
        allow_svn_commit=raw.get("allow_svn_commit", False),
        app_id=str(secrets.get("app_id") or "").strip(),
        app_secret=str(secrets.get("app_secret") or "").strip(),
        cursor_api_key=load_api_key(secrets) if "cursor" in enabled else "",
        local_api_host=str(raw.get("local_api_host") or "127.0.0.1").strip(),
        local_api_port=api_port,
        bot_name=bot_name,
        default_backend=normalize_backend(raw.get("default_backend")),
        codex_model=str(raw.get("codex_model") or "").strip(),
        codex_effort=str(raw.get("codex_effort") or "").strip(),
        codex_bin=str(raw.get("codex_bin") or "").strip(),
        codex_fast=codex_fast_setting(raw.get("codex_fast")),
        cursor_fast=normalize_fast(raw.get("cursor_fast")),
        antigravity_model=str(raw.get("antigravity_model") or "").strip(),
        antigravity_effort=antigravity_effort,
        antigravity_bin=str(raw.get("antigravity_bin") or "").strip(),
        antigravity_proxy=antigravity_proxy,
        antigravity_no_proxy=str(raw.get("antigravity_no_proxy") or "").strip(),
    )
    if loaded.local_api_host != "127.0.0.1":
        raise RuntimeError("本机协作只允许绑定 127.0.0.1")
    from bridge.feishu.cards import set_reply_card_title

    set_reply_card_title(bot_name)
    return loaded


def read_local_api_token(*, editable: bool = False, local: bool = True) -> str:
    """本机协作按轮重读凭据。编辑需要独立密钥。"""
    secrets = _read_json(SECRETS_PATH)
    token = str(secrets.get("local_api_token") or "").strip()
    if not local or len(token) < 32:
        return ""
    if not editable:
        return token
    raw = secrets.get("local_api_edit_token")
    edit_token = raw.strip() if isinstance(raw, str) else ""
    if len(edit_token) >= 32 and edit_token != token:
        return edit_token
    return ""


def console_python(executable: str) -> str:
    exe = Path(executable)
    if exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.is_file():
            return str(console)
    return str(exe)
