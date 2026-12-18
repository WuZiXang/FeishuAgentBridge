"""定位本机 agy 命令行、组装 代理环境变量，以及查询可用模型清单。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from bridge.config import normalize_proxy_url, write_text_atomic
from bridge.paths import ANTIGRAVITY_MODELS_CACHE
from bridge.codex.workspace import agent_environment

# 这个前缀标在对话 id 前面，桥靠它分清一条对话属于 Antigravity。
ANTIGRAVITY_PREFIX = "antigravity:"
DEFAULT_NO_PROXY = ("localhost", "127.0.0.1", "::1", "[::1]")
PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "GRPC_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "grpc_proxy",
)
_PROXY_KEYS_LOWER = frozenset({key.lower() for key in (*PROXY_ENV_KEYS, "NODE_USE_ENV_PROXY")})
_NO_PROXY_KEYS_LOWER = frozenset({"no_proxy", "no_grpc_proxy"})
_MODELS_CACHE_TTL_SEC = 300.0
_MODELS_CACHE_MAX_KEYS = 8
_MODELS_TIMEOUT_SEC = 30.0
MODELS_CACHE_PATH = ANTIGRAVITY_MODELS_CACHE
_MODELS_LOCK = threading.Lock()
_MODELS_DISK_LOCK = threading.Lock()
_MODELS_SEQ = 0
_MODELS_CACHE_BY_KEY: dict[tuple[str, str, str], dict[str, Any]] = {}
_MODELS_INFLIGHT: dict[tuple[str, str, str], list[Callable[[list[dict[str, str]]], None]]] = {}


def clear_models_cache(*, include_disk: bool = False) -> None:
    with _MODELS_LOCK:
        _MODELS_CACHE_BY_KEY.clear()
    if include_disk:
        with _MODELS_DISK_LOCK:
            try:
                MODELS_CACHE_PATH.unlink(missing_ok=True)
            except OSError:
                pass


def _disk_cache_key(cache_key: tuple[str, str, str]) -> str:
    """磁盘缓存键只存哈希，绝不把代理地址或凭据写入磁盘文件。"""
    raw = f"{os.path.normcase(cache_key[0])}\0{cache_key[1]}\0{cache_key[2]}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _normalize_model_items(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list):
        return []
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("id") or item.get("modelId") or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        name = str(item.get("name") or slug).strip()
        efforts = str(item.get("efforts") or "").strip()
        default_effort = str(item.get("default_effort") or "").strip()
        normalized.append({"id": slug, "name": name, "efforts": efforts, "default_effort": default_effort})
    return normalized


def _load_disk_models(cache_key: tuple[str, str, str]) -> list[dict[str, str]]:
    disk_key = _disk_cache_key(cache_key)
    with _MODELS_DISK_LOCK:
        path = Path(MODELS_CACHE_PATH)
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    entries = data.get("entries") if isinstance(data, dict) else None
    record = entries.get(disk_key) if isinstance(entries, dict) else None
    if not isinstance(record, dict):
        return []
    return _normalize_model_items(record.get("items"))


def _save_disk_models(cache_key: tuple[str, str, str], items: list[dict[str, str]], *, source: str) -> None:
    normalized = _normalize_model_items(items)
    if not normalized:
        return
    disk_key = _disk_cache_key(cache_key)
    with _MODELS_DISK_LOCK:
        path = Path(MODELS_CACHE_PATH)
        entries: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("entries"), dict):
                    entries = dict(loaded["entries"])
            except (OSError, ValueError):
                entries = {}
        entries[disk_key] = {"items": normalized, "source": source, "at": time.time()}
        while len(entries) > _MODELS_CACHE_MAX_KEYS:
            candidates = [k for k in entries if k != disk_key]
            if not candidates:
                break
            victim = min(
                candidates,
                key=lambda k: float(entries[k].get("at") or 0.0) if isinstance(entries[k], dict) else 0.0,
            )
            entries.pop(victim, None)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, json.dumps({"entries": entries}, ensure_ascii=False, indent=2))
        except OSError:
            pass


def is_antigravity_agent(agent_id: str | None) -> bool:
    return str(agent_id or "").startswith(ANTIGRAVITY_PREFIX)


def conversation_of(agent_id: str | None) -> str:
    raw = str(agent_id or "")
    return raw[len(ANTIGRAVITY_PREFIX) :] if raw.startswith(ANTIGRAVITY_PREFIX) else ""


def find_antigravity(configured: str = "") -> Path | None:
    """依次查：config.json 的 antigravity_bin、环境变量 AGY_BIN/AGY_CMD、PATH、默认安装目录。"""
    for raw in (configured, os.environ.get("AGY_BIN", ""), os.environ.get("AGY_CMD", "")):
        raw = (raw or "").strip()
        if raw and Path(raw).is_file():
            return Path(raw)
    on_path = shutil.which("agy")
    if on_path:
        return Path(on_path)
    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        candidates.append(Path(local) / "agy" / "bin" / "agy.exe")
    candidates.append(Path.home() / ".local" / "bin" / ("agy.exe" if os.name == "nt" else "agy"))
    for path in candidates:
        if path.is_file():
            return path
    return None


def merge_no_proxy(*raw_values: str) -> str:
    """合并 NO_PROXY 列表，保证回环地址始终放行且不重复。"""
    items: list[str] = list(DEFAULT_NO_PROXY)
    seen = {item.lower() for item in items}
    for raw in raw_values:
        for token in re.split(r"[,;\s]+", str(raw or "").strip()):
            cleaned = token.strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                items.append(cleaned)
    return ",".join(items)


def antigravity_environment(
    base_env: Mapping[str, str],
    *,
    proxy: str = "",
    no_proxy: str = "",
) -> dict[str, str]:
    """仅作用于 agy 子进程的环境：按大小写无关清理父进程代理，再注入配置代理与回环旁路。"""
    env = agent_environment(base_env)
    inherited_no_proxy: list[str] = []
    for key in list(env):
        low = key.lower()
        if low in _PROXY_KEYS_LOWER:
            env.pop(key, None)
        elif low in _NO_PROXY_KEYS_LOWER:
            inherited_no_proxy.append(str(env.pop(key, "")))
    merged_no_proxy = merge_no_proxy(*inherited_no_proxy, no_proxy)
    env["NO_PROXY"] = merged_no_proxy
    env["no_proxy"] = merged_no_proxy
    env["NO_GRPC_PROXY"] = merged_no_proxy
    normalized = normalize_proxy_url(proxy) if (proxy or "").strip() else ""
    if normalized:
        for key in PROXY_ENV_KEYS:
            env[key] = normalized
        env["NODE_USE_ENV_PROXY"] = "1"
    return env


def strip_proxy_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """为 agy 拉起的本地 stdio MCP 显式清空代理环境变量（含混合大小写键），避免继承后端代理。"""
    cleaned = {str(k): str(v) for k, v in (env or {}).items() if str(k).lower() not in _PROXY_KEYS_LOWER}
    for key in (*PROXY_ENV_KEYS, "NODE_USE_ENV_PROXY"):
        cleaned[key] = ""
    return cleaned


def _parse_models_output(text: str) -> list[dict[str, str]]:
    """解析 agy models 输出（兼容 JSON 与文本表格/列表）。"""
    raw = (text or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        parsed = parsed.get("models") or parsed.get("data") or []
    if isinstance(parsed, list):
        found: list[dict[str, str]] = []
        for item in parsed:
            if isinstance(item, str) and item.strip():
                slug = item.strip()
                found.append({"id": slug, "name": slug, "efforts": "", "default_effort": ""})
            elif isinstance(item, dict):
                slug = str(item.get("id") or item.get("slug") or item.get("model") or item.get("name") or "").strip()
                if not slug:
                    continue
                name = str(item.get("display_name") or item.get("displayName") or item.get("name") or slug).strip()
                efforts_raw = item.get("efforts") or item.get("supported_efforts") or []
                efforts = "、".join(str(x).strip() for x in efforts_raw if str(x).strip()) if isinstance(efforts_raw, list) else ""
                default_effort = str(item.get("default_effort") or item.get("defaultEffort") or "").strip()
                found.append({"id": slug, "name": name, "efforts": efforts, "default_effort": default_effort})
        if found:
            return found
    found = []
    seen: set[str] = set()
    for line in raw.splitlines():
        cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
        if not cleaned or cleaned.startswith(("-", "=", "#", "Fetching", "Available", "Models", "Model ", "NAME", "ID")):
            continue
        cleaned = cleaned.lstrip("*•> ").strip()
        parts = re.split(r"\t|\s{2,}", cleaned, maxsplit=1)
        head = parts[0].strip() if parts else ""
        if not head or " " in head or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{1,79}", head) or head in seen:
            continue
        seen.add(head)
        label = parts[1].strip() if len(parts) > 1 else head
        found.append({"id": head, "name": label, "efforts": "", "default_effort": ""})
    return found


def _models_cache_snapshot(
    config: Any = None,
    *,
    binary: Path | str | None = None,
    proxy: str | None = None,
    no_proxy: str | None = None,
) -> tuple[Path | None, str, str, tuple[str, str, str] | None]:
    resolved_bin = (
        Path(binary)
        if binary is not None and str(binary).strip()
        else find_antigravity(str(getattr(config, "antigravity_bin", "") or ""))
    )
    if resolved_bin is None:
        return None, "", "", None
    snap_proxy = str(getattr(config, "antigravity_proxy", "") or "") if proxy is None else str(proxy or "")
    snap_no_proxy = str(getattr(config, "antigravity_no_proxy", "") or "") if no_proxy is None else str(no_proxy or "")
    return resolved_bin, snap_proxy, snap_no_proxy, (str(resolved_bin), snap_proxy, snap_no_proxy)


def cached_models(config: Any = None) -> tuple[list[dict[str, str]], bool]:
    """立即返回当前配置键缓存的模型列表与是否已过时，绝不阻塞调用线程（供 Tk 界面下拉使用）。

    内存尚无缓存时优先回落到桥私有磁盘缓存 models_cache.json（毫秒级返回），同时标记 stale=True 触发后台静默更新。
    """
    _binary, _proxy, _no_proxy, cache_key = _models_cache_snapshot(config)
    if cache_key is None:
        return [], False
    now = time.monotonic()
    with _MODELS_LOCK:
        entry = _MODELS_CACHE_BY_KEY.get(cache_key)
        if entry is not None and entry["items"]:
            stale = (now - entry["at"]) >= _MODELS_CACHE_TTL_SEC
            return list(entry["items"]), stale
    disk_items = _load_disk_models(cache_key)
    if disk_items:
        return disk_items, True
    return [], True


def _store_models_entry(cache_key: tuple[str, str, str], *, at: float, items: list[dict[str, str]], source: str, seq: int) -> None:
    _MODELS_CACHE_BY_KEY[cache_key] = {"at": at, "items": items, "source": source, "seq": seq}
    while len(_MODELS_CACHE_BY_KEY) > _MODELS_CACHE_MAX_KEYS:
        candidates = [key for key in _MODELS_CACHE_BY_KEY if key != cache_key]
        if not candidates:
            break
        victim = min(candidates, key=lambda key: (_MODELS_CACHE_BY_KEY[key]["seq"], _MODELS_CACHE_BY_KEY[key]["at"]))
        _MODELS_CACHE_BY_KEY.pop(victim, None)


def record_models(
    config: Any,
    items: list[dict[str, str]],
    *,
    binary: Path | str | None = None,
    proxy: str | None = None,
    no_proxy: str | None = None,
) -> None:
    """用 ACP session/new 返回的可用模型按调用时配置快照刷新对应键缓存，优先级高于普通 agy models 查询。"""
    global _MODELS_SEQ
    if not items:
        return
    _binary, _proxy, _no_proxy, cache_key = _models_cache_snapshot(
        config, binary=binary, proxy=proxy, no_proxy=no_proxy
    )
    if cache_key is None:
        return
    normalized = _normalize_model_items(items)
    if not normalized:
        return
    with _MODELS_LOCK:
        _MODELS_SEQ += 1
        _store_models_entry(cache_key, at=time.monotonic(), items=normalized, source="acp", seq=_MODELS_SEQ)
    _save_disk_models(cache_key, normalized, source="acp")


def refresh_models_async(config: Any = None, *, on_done: Callable[[list[dict[str, str]]], None] | None = None) -> bool:
    """在后台线程刷新模型清单，使用发起时的配置快照并去重，避免阻塞界面或覆盖更新的 ACP 清单。

    若同配置快照的查询已在途，仍会挂接本次传入的 on_done 回调，确保界面在查询完成后立刻回填下拉框。
    """
    binary, proxy, no_proxy, cache_key = _models_cache_snapshot(config)
    if binary is None or cache_key is None:
        return False
    with _MODELS_LOCK:
        existing_waiters = _MODELS_INFLIGHT.get(cache_key)
        if existing_waiters is not None:
            if on_done is not None:
                existing_waiters.append(on_done)
            return False
        _MODELS_INFLIGHT[cache_key] = [on_done] if on_done is not None else []

    def _work() -> None:
        items: list[dict[str, str]] = []
        try:
            items = list_models(None, refresh=True, binary=binary, proxy=proxy, no_proxy=no_proxy)
        finally:
            with _MODELS_LOCK:
                callbacks = _MODELS_INFLIGHT.pop(cache_key, [])
        for callback in callbacks:
            try:
                callback(list(items))
            except Exception:
                pass

    threading.Thread(target=_work, name="antigravity_models", daemon=True).start()
    return True


def list_models(
    config: Any = None,
    *,
    refresh: bool = False,
    binary: Path | str | None = None,
    proxy: str | None = None,
    no_proxy: str | None = None,
) -> list[dict[str, str]]:
    """通过 agy models 查询可用模型清单并短暂缓存。

    注：实测 agy 1.5.30 的 `agy models` 子命令仅支持 `-h/--help`，不接受 `--gemini-dir` / `--cli_dir_name`，
    只读取本机 keyring 凭据并经配置代理访问模型列表接口，不会加载个人 MCP；同配置快照下 ACP 会话回报的
    模型清单优先于晚返回的 `agy models` 查询结果。
    """
    global _MODELS_SEQ
    resolved_bin, snap_proxy, snap_no_proxy, cache_key = _models_cache_snapshot(
        config, binary=binary, proxy=proxy, no_proxy=no_proxy
    )
    if resolved_bin is None or cache_key is None:
        return []
    now = time.monotonic()
    with _MODELS_LOCK:
        existing = _MODELS_CACHE_BY_KEY.get(cache_key)
        if not refresh and existing is not None and existing["items"] and now - existing["at"] < _MODELS_CACHE_TTL_SEC:
            return list(existing["items"])
        started_seq = _MODELS_SEQ
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
    env = antigravity_environment(os.environ, proxy=snap_proxy, no_proxy=snap_no_proxy)
    items: list[dict[str, str]] = []
    try:
        completed = subprocess.run(
            [str(resolved_bin), "models"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_MODELS_TIMEOUT_SEC,
            creationflags=flags,
        )
        if completed.returncode == 0:
            items = _parse_models_output(completed.stdout)
    except (OSError, subprocess.SubprocessError):
        items = []
    done_at = time.monotonic()
    should_persist = False
    result: list[dict[str, str]] = []
    with _MODELS_LOCK:
        entry = _MODELS_CACHE_BY_KEY.get(cache_key)
        acp_fresh = (
            entry is not None
            and entry.get("source") == "acp"
            and bool(entry["items"])
            and (done_at - entry["at"]) < _MODELS_CACHE_TTL_SEC
        )
        superseded = entry is not None and entry.get("seq", 0) > started_seq
        if acp_fresh or superseded:
            result = list(entry["items"]) if entry is not None else []
        elif items:
            _MODELS_SEQ += 1
            _store_models_entry(cache_key, at=done_at, items=items, source="cli", seq=_MODELS_SEQ)
            should_persist = True
            result = list(items)
        elif entry is not None and entry["items"]:
            result = list(entry["items"])
        else:
            result = []
    if should_persist:
        _save_disk_models(cache_key, result, source="cli")
    elif not result:
        result = _load_disk_models(cache_key)
    return result
