"""本目录的飞书桥拉起的进程：识别、记录、结束。

只认本目录 app.py 的完整路径，目录改名或同机另有副本时不会认错。
bridge 和它拉起的 MCP 都在 bridge 进程树下面；树和创建时间记在 data\\state 里，
桥异常退出后，下次启动只清理记录里创建时间对得上的进程，pid 被系统复用也不会误杀。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

import psutil

from bridge.config import write_text_atomic
from bridge.paths import OWNED_PIDS_FILE, ROOT

KILL_WAIT_SEC = 5.0


@dataclass(frozen=True)
class ProcInfo:
    pid: int
    ppid: int
    name: str
    cmdline: str


def _norm(text: str) -> str:
    return (text or "").replace("/", "\\").lower()


def _app_marker() -> str:
    return _norm(str(ROOT / "app.py"))


def _root_marker() -> str:
    return _norm(str(ROOT)).rstrip("\\") + "\\"


def command_is_our_app(command: str) -> bool:
    text = _norm(command)
    marker = _app_marker()
    start = text.find(marker)
    while start >= 0:
        after = text[start + len(marker) : start + len(marker) + 1]
        if after in {"", " ", '"'}:
            return True
        start = text.find(marker, start + 1)
    return False


def is_our_app(proc: ProcInfo, *, include_self: bool = False) -> bool:
    if not include_self and proc.pid == os.getpid():
        return False
    return command_is_our_app(proc.cmdline)


def is_our_bridge(proc: ProcInfo) -> bool:
    text = _norm(f"{proc.name} {proc.cmdline}")
    return "cursor-sdk-bridge" in text and _root_marker() in text


def is_carried_mcp(proc: ProcInfo) -> bool:
    """仅匹配当前安装目录下的桥接脚本。"""
    text = _norm(proc.cmdline)
    return _norm(str(ROOT / "bridge" / "codex" / "mcp_shim.py")) in text


def list_processes() -> list[ProcInfo]:
    items: list[ProcInfo] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline"]):
        info = proc.info
        items.append(
            ProcInfo(
                pid=int(info.get("pid") or 0),
                ppid=int(info.get("ppid") or 0),
                name=str(info.get("name") or ""),
                cmdline=" ".join(info.get("cmdline") or []),
            )
        )
    return items


def pid_alive(pid: int) -> bool:
    return pid > 0 and psutil.pid_exists(pid)


def _terminate(procs: list[psutil.Process], timeout: float = KILL_WAIT_SEC) -> list[int]:
    me = os.getpid()
    procs = [proc for proc in procs if proc.pid != me]
    for proc in procs:
        try:
            proc.kill()
        except psutil.Error:
            pass
    gone, _alive = psutil.wait_procs(procs, timeout=timeout)
    return sorted(proc.pid for proc in gone)


def _tree(pid: int) -> list[psutil.Process]:
    try:
        root = psutil.Process(pid)
        return [root, *root.children(recursive=True)]
    except psutil.Error:
        return []


def kill_tree(pid: int, timeout: float = KILL_WAIT_SEC) -> list[int]:
    """结束 pid 和它的全部子孙进程，返回已经结束的 pid。"""
    if pid <= 0 or pid == os.getpid():
        return []
    return _terminate(_tree(pid), timeout)


def bridge_pids_from_client(client: object) -> set[int]:
    owned = getattr(client, "_owned_bridge", None)
    pids: set[int] = set()
    for holder in (getattr(owned, "process", None), getattr(owned, "endpoint", None)):
        pid = getattr(holder, "pid", None)
        if isinstance(pid, int) and pid > 0:
            pids.add(pid)
    return pids


def _read_registry() -> list[dict]:
    try:
        data = json.loads(OWNED_PIDS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("processes") if isinstance(data, dict) else None
    return [item for item in items or [] if isinstance(item, dict)]


def _matches(proc: psutil.Process, created: float) -> bool:
    try:
        return abs(proc.create_time() - created) < 1.0
    except psutil.Error:
        return False


def _recorded_alive() -> list[psutil.Process]:
    alive: list[psutil.Process] = []
    for item in _read_registry():
        try:
            proc = psutil.Process(int(item["pid"]))
            created = float(item["created"])
        except (psutil.Error, KeyError, TypeError, ValueError):
            continue
        if _matches(proc, created):
            alive.append(proc)
    return alive


def remember_tree(root_pids: set[int]) -> None:
    """记下这些进程和它们现在的子孙。之前记过、现在还活着的保留。"""
    entries: dict[int, float] = {}
    for proc in _recorded_alive():
        try:
            entries[proc.pid] = proc.create_time()
        except psutil.Error:
            pass
    for pid in root_pids:
        for proc in _tree(pid):
            try:
                entries[proc.pid] = proc.create_time()
            except psutil.Error:
                pass
    OWNED_PIDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"processes": [{"pid": pid, "created": created} for pid, created in sorted(entries.items())]}
    write_text_atomic(OWNED_PIDS_FILE, json.dumps(payload, ensure_ascii=False, indent=1))


def forget_recorded() -> None:
    try:
        OWNED_PIDS_FILE.unlink()
    except FileNotFoundError:
        pass


def sweep_recorded() -> list[int]:
    """结束记录里还活着、创建时间对得上的进程和它们的子孙，然后清空记录。"""
    procs: dict[int, psutil.Process] = {}
    for proc in _recorded_alive():
        for member in _tree(proc.pid):
            procs.setdefault(member.pid, member)
    killed = _terminate(list(procs.values())) if procs else []
    forget_recorded()
    return killed


def sweep_orphan_bridges() -> list[int]:
    """本目录的 bridge 父进程已经不在时，连同它的子孙一起结束。"""
    killed: list[int] = []
    for proc in list_processes():
        if is_our_bridge(proc) and not pid_alive(proc.ppid):
            killed.extend(kill_tree(proc.pid))
    return killed


def sweep_orphan_mcp() -> list[int]:
    """父进程已经不在的 MCP。还挂在现桥下面的由进程树带走，这里不动。"""
    procs = list_processes()
    alive = {proc.pid for proc in procs}
    killed: list[int] = []
    for proc in procs:
        if proc.pid == os.getpid() or proc.ppid in alive or not is_carried_mcp(proc):
            continue
        killed.extend(kill_tree(proc.pid))
    return killed
