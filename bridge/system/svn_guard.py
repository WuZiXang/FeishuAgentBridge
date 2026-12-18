"""拦住没有权限的 SVN 上传。

做法：桥启动时在自己进程的 PATH 最前面放一个目录，里面有一个 svn.cmd。模型在命令行里敲 svn 时
先找到它，它调用本文件：查看、更新这类子命令原样转给真正的 svn；会改仓库的子命令先看
「现在跑着的这一轮，发送者有没有上传 SVN 的权限」，没有就拒绝。

只改桥自己进程的 PATH，你自己开的终端和 TortoiseSVN 不受影响。
这道拦截能挡住照常敲命令的情况，挡不住用完整路径直接调用 svn.exe，所以提示词里同时写了禁止。

桥这一侧：install() 装好替身，enter() / leave() 记下每一轮的工作区和有没有权限。
替身这一侧：main()，由 svn.cmd 调用，只用标准库。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

GUARD_DIR_NAME = "svn_guard"
STATE_NAME = "running.json"
# 桥异常退出时状态文件会留下。超过这么久没更新的记录不算数。
STALE_SEC = 7 * 60 * 60

# 一定会改仓库的子命令。
ALWAYS_WRITE = {"commit", "ci", "import", "lock", "unlock"}
# 只有目标是仓库地址时才改仓库的子命令。对本地工作副本做这些只是改文件，不归这里管。
WRITE_ON_URL = {"copy", "cp", "move", "mv", "rename", "ren", "delete", "del", "remove", "rm", "mkdir"}
# 这些选项后面跟一个值，找子命令时要跳过。
_VALUE_OPTIONS = {
    "--username", "--password", "--config-dir", "--config-option", "-m", "--message", "-F", "--file",
    "-r", "--revision", "-c", "--change", "--depth", "--set-depth", "--changelist", "--cl", "--targets",
    "--encoding", "--editor-cmd", "--native-eol", "--limit", "-l", "--accept", "--diff-cmd", "-x", "--extensions",
}

_lock = threading.Lock()
_turns: dict[int, tuple[str, bool]] = {}
_seq = 0
_state_path: Path | None = None


# ---------------- 桥这一侧 ----------------


def guard_dir() -> Path:
    from bridge.paths import BRIDGE_STATE_DIR

    return BRIDGE_STATE_DIR / GUARD_DIR_NAME


def real_svn(exclude: Path | None = None) -> str:
    """PATH 上真正的 svn，跳过替身所在的目录。"""
    skip = str(exclude.resolve()).lower() if exclude is not None else ""
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder:
            continue
        try:
            if skip and str(Path(folder).resolve()).lower() == skip:
                continue
        except OSError:
            continue
        for name in ("svn.exe", "svn"):
            candidate = Path(folder) / name
            if candidate.is_file():
                return str(candidate)
    return ""


def install() -> str:
    """装好替身并把它放到本进程 PATH 的最前面。返回一句给日志看的说明。"""
    global _state_path
    folder = guard_dir()
    target = real_svn(folder)
    if not target:
        return "PATH 上没有 svn，没有装 SVN 上传拦截"
    folder.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    if python.lower().endswith("pythonw.exe"):
        console = Path(python).with_name("python.exe")
        if console.is_file():
            python = str(console)
    # cmd 文件只写 ASCII，实际路径通过 Unicode 环境变量传递。
    os.environ["FEISHU_SVN_PYTHON"] = python
    os.environ["FEISHU_SVN_SCRIPT"] = str(Path(__file__).resolve())
    (folder / "svn.cmd").write_text(
        '@echo off\n"%FEISHU_SVN_PYTHON%" "%FEISHU_SVN_SCRIPT%" %*\n', encoding="ascii", newline="\r\n"
    )
    (folder / "real_svn.txt").write_text(target, encoding="utf-8")
    _state_path = folder / STATE_NAME
    _write_state()
    parts = [item for item in os.environ.get("PATH", "").split(os.pathsep) if item]
    here = str(folder)
    if not parts or parts[0].lower() != here.lower():
        parts = [here] + [item for item in parts if item.lower() != here.lower()]
        os.environ["PATH"] = os.pathsep.join(parts)
    return f"SVN 上传拦截已装好，真正的 svn 是 {target}"


def _write_state() -> None:
    path = _state_path
    if path is None:
        return
    data = {
        "updated": time.time(),
        "turns": [{"workspace": workspace, "allowed": allowed} for workspace, allowed in _turns.values()],
    }
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # 不能继续使用可能带有上一轮写权限的状态。
        path.unlink(missing_ok=True)
        raise


def enter(workspace: Path | str | None, allowed: bool) -> int:
    """一轮开始。返回的号交给 leave。"""
    global _seq
    with _lock:
        _seq += 1
        ticket = _seq
        _turns[ticket] = (str(workspace or ""), bool(allowed))
        try:
            _write_state()
        except OSError:
            _turns.pop(ticket, None)
            raise
    return ticket


def leave(ticket: int) -> None:
    with _lock:
        if _turns.pop(ticket, None) is not None:
            _write_state()


# ---------------- 替身这一侧 ----------------


def subcommand_of(args: list[str]) -> tuple[str, list[str]]:
    """返回子命令和它后面的参数。"""
    index = 0
    while index < len(args):
        item = args[index]
        if item in _VALUE_OPTIONS:
            index += 2
            continue
        if item.startswith("-"):
            index += 1
            continue
        return item.lower(), args[index + 1 :]
    return "", []


def _is_repo_target(item: str) -> bool:
    """仓库地址有两种写法：带 :// 的完整地址，和 ^/ 开头的仓库相对地址。"""
    return "://" in item or item.startswith("^/")


def _targets_files(args: list[str]) -> list[str]:
    found: list[str] = []
    for index, item in enumerate(args):
        if item == "--targets" and index + 1 < len(args):
            found.append(args[index + 1])
        elif item.startswith("--targets="):
            found.append(item.split("=", 1)[1])
    return found


def _names_repo_target(args: list[str], rest: list[str]) -> bool:
    if any(_is_repo_target(item) for item in rest if not item.startswith("-")):
        return True
    # 目标也可以写在 --targets 指向的清单里，命令行上看不到地址。清单读不出来时按会改仓库算。
    for path in _targets_files(args):
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return True
        if any(_is_repo_target(line.strip()) for line in lines):
            return True
    return False


def is_repo_write(args: list[str]) -> bool:
    name, rest = subcommand_of(args)
    if name in ALWAYS_WRITE:
        return True
    if name in WRITE_ON_URL:
        return _names_repo_target(args, rest)
    if name in {"propset", "pset", "ps", "propdel", "pdel", "pd", "propedit", "pedit", "pe"}:
        return "--revprop" in args or _names_repo_target(args, rest)
    return False


def _inside(path: str, root: str) -> bool:
    try:
        child = os.path.normcase(os.path.abspath(path))
        parent = os.path.normcase(os.path.abspath(root))
    except (OSError, ValueError):
        return False
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


def write_allowed(state: dict | None, cwd: str, now: float | None = None) -> bool:
    """现在这次上传放不放行。

    看当前目录落在哪几轮的工作区里，这几轮的发送者都有权限才放行。
    当前目录不在任何一轮的工作区里时，要求所有在跑的轮次都有权限。
    读不到状态、状态太旧、没有任何一轮在跑，一律不放行。
    """
    if not isinstance(state, dict):
        return False
    current = time.time() if now is None else now
    try:
        if current - float(state.get("updated") or 0) > STALE_SEC:
            return False
    except (TypeError, ValueError):
        return False
    turns = [item for item in (state.get("turns") or []) if isinstance(item, dict)]
    if not turns:
        return False
    here = [item for item in turns if item.get("workspace") and _inside(cwd, str(item["workspace"]))]
    return all(bool(item.get("allowed")) for item in (here or turns))


def main(argv: list[str]) -> int:
    folder = Path(os.environ.get("FEISHU_SVN_GUARD_DIR") or Path(__file__).resolve().parents[2] / "data" / "state" / GUARD_DIR_NAME)
    try:
        target = (folder / "real_svn.txt").read_text(encoding="utf-8").strip()
    except OSError:
        target = ""
    if not target or not Path(target).is_file():
        target = shutil.which("svn.exe") or ""
    if not target:
        sys.stderr.write("svn: 找不到真正的 svn.exe\n")
        return 1
    if is_repo_write(argv):
        try:
            state = json.loads((folder / STATE_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        if not write_allowed(state, os.getcwd()):
            sys.stderr.write(
                "svn: 已拒绝。这一轮的发送者没有「上传 SVN」权限，这条命令会改动仓库，没有执行。\n"
                "不要换别的办法再试，直接告诉用户没有这项权限。\n"
            )
            return 1
    return subprocess.call([target, *argv])


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    raise SystemExit(main(sys.argv[1:]))
