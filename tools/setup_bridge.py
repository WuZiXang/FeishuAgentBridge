"""Local onboarding. Never pass secrets on the command line, or print their values."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridge.config import allowed_workspace_location, BACKENDS, load_config, write_text_atomic, workspace_presets
from bridge.paths import CONFIG_PATH, SECRETS_PATH, DATA_DIR
from bridge.codex.locate import find_codex
from bridge.antigravity.locate import find_antigravity


def read(path):
    result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        raise ValueError(path.name + " 格式错误")
    return result


def save(path, payload):
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", require_replace=True)


def detect():
    found = []
    if find_codex():
        found.append("codex")
    if find_antigravity():
        found.append("antigravity")
    if os.getenv("CURSOR_API_KEY") or (ROOT / ".cursor_api_key").is_file():
        found.append("cursor")
    return found


def initialize(args):
    # Never merge a template into an existing config or recreate a partial database.
    if not CONFIG_PATH.exists():
        config = read(ROOT / "config.example.json")
        selected = args.backend or next(iter(detect()), "codex")
        config.update(default_backend=selected, enabled_backends=[selected])
        if args.workspace:
            root = Path(args.workspace).expanduser().resolve()
            if not root.is_dir() or not allowed_workspace_location(root):
                raise ValueError("请指定独立、已存在的工作区")
            config["workspace"] = str(root)
        if args.model:
            field = "model_id" if selected == "cursor" else selected + "_model"
            config[field] = args.model
        if args.name:
            config["bot_name"] = args.name
        save(CONFIG_PATH, config)
    elif any((args.backend, args.name, args.model, args.workspace)):
        raise ValueError("已保留已有配置。请在本机修改 config.json 或运行向导。")
    if not SECRETS_PATH.exists():
        save(SECRETS_PATH, read(ROOT / "secrets.example.json"))
    if not (DATA_DIR / "conversations").exists():
        from tools.migrate_sessions import migrate
        migrate(DATA_DIR, "init")


def check():
    from app import _mismatched
    issues = []
    if sys.version_info[:2] != (3, 14) or sys.prefix == sys.base_prefix:
        issues.append("Python 3.14 .venv")
    if _mismatched():
        issues.append("requirements.txt")
    config = read(CONFIG_PATH) if CONFIG_PATH.is_file() else {}
    secrets = read(SECRETS_PATH) if SECRETS_PATH.is_file() else {}
    for key in ("app_id", "app_secret"):
        if not isinstance(secrets.get(key), str) or not secrets[key].strip():
            issues.append(key)
    if not config.get("owner_open_ids"):
        issues.append("owner_open_ids")
    enabled = config.get("enabled_backends", [config.get("default_backend")])
    if not isinstance(enabled, list):
        issues.append("enabled_backends")
        enabled = []
    if "codex" in enabled and not find_codex(config.get("codex_bin", "")):
        issues.append("codex_bin")
    if "antigravity" in enabled and not find_antigravity(config.get("antigravity_bin", "")):
        issues.append("antigravity_bin")
    if "cursor" in enabled:
        from bridge.config import load_api_key
        if not config.get("model_id"):
            issues.append("model_id")
        if not load_api_key(secrets):
            issues.append("cursor_api_key")
    try:
        if any(not path.is_dir() for _, path in workspace_presets(config)):
            issues.append("workspace/extra_workspaces")
    except (RuntimeError, ValueError, OSError, TypeError):
        issues.append("workspace/extra_workspaces")
    if not any(k in issues for k in ("app_id", "app_secret", "owner_open_ids")):
        try:
            cfg = load_config()
            cfg.validate_for_start()
        except (RuntimeError, ValueError, OSError, TypeError):
            issues.append("配置格式、ID 或工作区，请打开向导检查")
    if secrets.get("local_api_token"):
        if len(str(secrets["local_api_token"])) < 32:
            issues.append("local_api_token")
        if not config.get("local_api_port"):
            issues.append("local_api_port")
    if secrets.get("local_api_edit_token") and (
        secrets["local_api_edit_token"] == secrets.get("local_api_token")
        or len(str(secrets["local_api_edit_token"])) < 32
    ):
        issues.append("local_api_edit_token")
    try:
        from bridge.store import SessionStore
        SessionStore().close()
    except Exception:
        issues.append("data/conversations")
    from bridge.prompts import load_constraint
    for key in ("Common.txt", "External.txt", "ExternalEdit.txt"):
        try:
            load_constraint(key)
        except RuntimeError:
            issues.append(key)
    return issues


def wizard():
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

    config, secrets = read(CONFIG_PATH), read(SECRETS_PATH)
    window = tk.Tk()
    window.title("Feishu Agent Bridge · 本机配置")
    panel = ttk.Frame(window, padding=22)
    panel.pack(fill="both", expand=True)
    panel.columnconfigure(1, weight=1)
    ttk.Label(panel, text="连接你的飞书自建应用", font=("Microsoft YaHei UI", 15, "bold")).grid(
        row=0, column=0, columnspan=3, sticky="w")
    ttk.Label(panel, text="只写入这台电脑。已保存的密钥留空即可保留。请勿把密钥发给 Agent。").grid(
        row=1, column=0, columnspan=3, sticky="w", pady=(5, 15))
    fields = {}
    def add(key, title, initial="", hidden=False):
        row = len(fields) + 2
        ttk.Label(panel, text=title).grid(row=row, column=0, sticky="w", pady=5, padx=(0, 14))
        fields[key] = var = tk.StringVar(value=initial)
        if key == "backend":
            widget = ttk.Combobox(panel, textvariable=var, values=BACKENDS, state="readonly")
        else:
            widget = ttk.Entry(panel, textvariable=var, width=48, show="*" if hidden else "")
        widget.grid(row=row, column=1, sticky="ew")
        return row

    add("backend", "默认后端", config["default_backend"])
    add("bot_name", "回复卡片标题", config["bot_name"])
    row = add("workspace", "工作区", config["workspace"])
    def browse():
        path = filedialog.askdirectory(parent=window, mustexist=True)
        if path:
            fields["workspace"].set(path)
    ttk.Button(panel, text="浏览", command=browse, width=7).grid(row=row, column=2, padx=(6, 0))
    add("owners", "管理员 open_id", ",".join(config.get("owner_open_ids", [])))
    add("app_id", "飞书 App ID", secrets.get("app_id", ""))
    add("app_secret", "飞书 App Secret", hidden=True)
    add("model_id", "Cursor 模型（仅 Cursor）", config.get("model_id", ""))
    add("cursor_api_key", "Cursor API Key", hidden=True)
    ttk.Label(panel, text="多个管理员用英文逗号分隔。Codex 和 Antigravity 使用本机 CLI 的登录。").grid(
        row=10, column=0, columnspan=3, sticky="w", pady=(10, 0))
    done = False
    def apply():
        nonlocal done
        values = {key: var.get().strip() for key, var in fields.items()}
        owners = [v.strip() for v in values["owners"].split(",") if v.strip()]
        if not owners or not all(re.fullmatch(r"ou_[A-Za-z0-9_-]+", v) for v in owners):
            return messagebox.showerror("请核对", "请填写当前应用下以 ou_ 开头的管理员 open_id")
        if not values["app_id"].startswith("cli_") or not (values["app_secret"] or
                secrets.get("app_secret") and secrets.get("app_id") == values["app_id"]):
            return messagebox.showerror("请核对", "请填写飞书 App ID 和对应 App Secret")
        backend = values["backend"]
        chosen = config.get("enabled_backends", [])
        # Preserve an explicitly configured multi-backend installation.
        selected = [backend] if len(chosen) <= 1 else list(dict.fromkeys([backend, *chosen]))
        updated = dict(config, default_backend=backend, enabled_backends=selected, owner_open_ids=owners,
                       workspace=values["workspace"], bot_name=values["bot_name"], model_id=values["model_id"])
        if not updated["bot_name"] or len(updated["bot_name"]) > 40:
            return messagebox.showerror("请核对", "标题长度为 1 到 40 字")
        try:
            workspace = workspace_presets(updated)[0][1]
            if not workspace.is_dir() or not allowed_workspace_location(workspace):
                raise ValueError()
        except (ValueError, OSError, RuntimeError):
            return messagebox.showerror("请核对", "请挑选已存在且不包含机器人目录的工作区")
        secret_fields = {k: values[k] for k in ("app_id", "app_secret", "cursor_api_key") if values[k]}
        save(SECRETS_PATH, {**secrets, **secret_fields})
        save(CONFIG_PATH, updated)
        secrets.update(secret_fields)
        config.update(updated)
        issues = check()
        if issues:
            return messagebox.showwarning("已保存，仍需检查", "、".join(issues))
        messagebox.showinfo("本机检查通过", "现在可以运行 run.bat，再到飞书后台保存长连接。")
        done = True
        window.destroy()
    ttk.Button(panel, text="保存并检查", command=apply).grid(row=11, column=1, sticky="e", pady=(18, 0))
    window.mainloop()
    return 0 if done else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "wizard", "check"), nargs="?", default="wizard")
    parser.add_argument("--backend", choices=BACKENDS)
    parser.add_argument("--workspace")
    parser.add_argument("--name")
    parser.add_argument("--model")
    args = parser.parse_args()
    if args.action != "check":
        initialize(args)
    if args.action == "wizard":
        return wizard()
    issues = check()
    print(json.dumps({"ready": not issues, "needs": issues, "detected": detect(), "offline": True},
                     ensure_ascii=False))
    return int(bool(issues) and args.action == "check")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # A parse error or a malformed path might embed credentials. Do not log its value.
        print(f"无法配置（{type(exc).__name__}）。请检查本地 JSON、环境和目录，已有文件不自动覆盖。")
        sys.exit(1)
