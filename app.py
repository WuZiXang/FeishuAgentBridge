"""Feishu Agent Bridge的入口。固定用 Python 3.14，依赖按 requirements.txt 写死的版本核对。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from bridge.paths import PYTHON_LAUNCHER_ARG, PYTHON_VERSION

ROOT = Path(__file__).resolve().parent
REQUIREMENTS_FILE = ROOT / "requirements.txt"
_PIN_RE = re.compile(r"^\s*([A-Za-z0-9_.\-]+)\s*==\s*([^\s;#]+)")


def _creation_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0


def _show_error(text: str) -> None:
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    messagebox.showerror("无法启动", text)
    root.destroy()


def _required_python_executable() -> str:
    if sys.version_info[:2] == PYTHON_VERSION:
        return sys.executable
    for launcher in ("py", "pyw"):
        try:
            completed = subprocess.run(
                [launcher, PYTHON_LAUNCHER_ARG, "-c", "import sys; print(sys.executable)"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=_creation_flags(),
            )
        except Exception:
            continue
        path = (completed.stdout or "").strip()
        if completed.returncode == 0 and path:
            return path
    label = f"{PYTHON_VERSION[0]}.{PYTHON_VERSION[1]}"
    raise RuntimeError(f"未找到 Python {label}。请安装 {label}，或把 py 启动器的默认版本设为 {label}。")


def _reexec_required_python() -> None:
    if sys.version_info[:2] == PYTHON_VERSION:
        return
    try:
        target = Path(_required_python_executable())
    except RuntimeError as exc:
        _show_error(str(exc))
        raise SystemExit(1) from exc
    if sys.executable.lower().endswith("pythonw.exe"):
        windowed = target.with_name("pythonw.exe")
        if windowed.is_file():
            target = windowed
    os.execv(str(target), [str(target), str(Path(__file__).resolve()), *sys.argv[1:]])


def _pinned() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in REQUIREMENTS_FILE.read_text(encoding="utf-8").splitlines():
        matched = _PIN_RE.match(line)
        if matched:
            pins[matched.group(1)] = matched.group(2)
    return pins


def _mismatched() -> list[str]:
    from importlib import metadata

    wrong: list[str] = []
    for name, version in _pinned().items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            installed = ""
        if installed != version:
            wrong.append(f"{name}: {installed or '未安装'}，需要 {version}")
    return wrong


def _ensure_requirements() -> None:
    if sys.prefix == sys.base_prefix or _mismatched():
        raise RuntimeError("请运行 setup.bat 配置独立环境，然后双击 run.bat。")


def main() -> int:
    _reexec_required_python()
    try:
        _ensure_requirements()
    except Exception as exc:
        _show_error(str(exc))
        return 1
    from bridge.ui.window import run

    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
