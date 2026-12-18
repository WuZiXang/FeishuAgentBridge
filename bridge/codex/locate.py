"""找到本机的 codex 命令行，以及它的模型清单。

桌面版自带 codex.exe，目录名里有一串随版本变化的字符，所以每次用之前都重新找，不写死。
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

# 这个前缀标在对话 id 前面，桥靠它分清一条对话是 Cursor 的还是 Codex 的。
CODEX_PREFIX = "codex:"


def is_codex_agent(agent_id: str | None) -> bool:
    return str(agent_id or "").startswith(CODEX_PREFIX)


def thread_of(agent_id: str | None) -> str:
    raw = str(agent_id or "")
    return raw[len(CODEX_PREFIX) :] if raw.startswith(CODEX_PREFIX) else ""


def codex_home() -> Path:
    custom = os.environ.get("CODEX_HOME", "").strip()
    return Path(custom) if custom else Path.home() / ".codex"


def find_codex(configured: str = "") -> Path | None:
    """依次看：配置里写的路径、环境变量 CODEX_BIN、PATH、桌面版自带的那一份。找不到返回 None。"""
    for raw in (configured, os.environ.get("CODEX_BIN", "")):
        raw = (raw or "").strip()
        if raw and Path(raw).is_file():
            return Path(raw)
    on_path = shutil.which("codex")
    if on_path:
        return Path(on_path)
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        return None
    found = [path for path in Path(local, "OpenAI", "Codex", "bin").glob("*/codex.exe") if path.is_file()]
    if not found:
        return None
    # 桌面版更新后新旧目录可能并存，用最新的那一份。
    return max(found, key=lambda path: path.stat().st_mtime)


def list_models() -> list[dict[str, str]]:
    """codex 自己缓存的模型清单。读不到就返回空，不猜。"""
    path = codex_home() / "models_cache.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    models = data.get("models") if isinstance(data, dict) else None
    found: list[dict[str, str]] = []
    for item in models if isinstance(models, list) else []:
        if not isinstance(item, dict) or str(item.get("visibility") or "") != "list":
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        efforts = [
            str(level.get("effort") or "")
            for level in (item.get("supported_reasoning_levels") or [])
            if isinstance(level, dict) and level.get("effort")
        ]
        found.append(
            {
                "id": slug,
                "name": str(item.get("display_name") or slug),
                "efforts": "、".join(efforts),
                "default_effort": str(item.get("default_reasoning_level") or ""),
            }
        )
    return found
