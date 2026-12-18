"""Opt-in local stdio MCP configuration shared by all agent backends."""
from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

BRIDGE_MCP_NAME = "feishu_bridge"


def agent_environment(base: Mapping[str, str]) -> dict[str, str]:
    """Keep the bridge's application secrets out of agent and tool processes."""
    private = {"CURSOR_API_KEY", "FEISHU_APP_SECRET", "FEISHU_BRIDGE_TOOL_TOKEN", "FEISHU_BRIDGE_TOOL_URL"}
    return {key: value for key, value in base.items() if key.upper() not in private}


def workspace_mcp_specs(
    workspace: Path, *, enabled: bool, caps: Collection[str] | None, restricted: bool
) -> dict[str, dict[str, Any]]:
    """Only load explicitly trusted local programs in a regular, editable chat."""
    if not enabled or restricted or "edit_other_files" not in (caps or ()):
        return {}
    path = workspace / ".cursor" / "mcp.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"请检查工作区 MCP 配置 {path}") from exc
    servers = raw.get("mcpServers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        return {}
    found: dict[str, dict[str, Any]] = {}
    root = str(workspace.resolve())

    def expand(text: str) -> str:
        return text.replace("${workspaceFolder}", root)

    for name, spec in servers.items():
        if name == BRIDGE_MCP_NAME or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            continue
        if not isinstance(spec, dict) or spec.get("disabled") or spec.get("url"):
            continue
        command = spec.get("command")
        if not isinstance(command, str) or not command.strip():
            continue
        args, env = spec.get("args", []), spec.get("env", {})
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError(f"请检查工作区 MCP {name} 的 args")
        if not isinstance(env, dict) or not all(isinstance(value, str) for value in env.values()):
            raise ValueError(f"请检查工作区 MCP {name} 的 env")
        found[name] = {
            "command": expand(command.strip()),
            "args": [expand(arg) for arg in args],
            "cwd": root,
            "env": {key: expand(value) for key, value in env.items()},
        }
    return found
