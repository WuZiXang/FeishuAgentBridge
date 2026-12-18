"""重启本目录的飞书桥 app.py。入口是飞书桥目录下的 restart_app.py。

从飞书对话里启动时，本脚本挂在 app.py 下面。
先用 WMI 在进程树外再开一份自己，原来的这份退出后，树外那份才结束旧进程并启动，
结束 app.py 的进程树时因此不会把重启脚本一起结束。
只结束命令行里跑着本目录 app.py 的进程，以及它的子孙进程。
Cursor 自己的 python、技能服务不会动。没有旧进程时直接启动。
启动方式和 run.bat 一样，用项目虚拟环境，窗口打开后会自己开始监听。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from bridge.paths import ROOT, bridge_temp_dir
from bridge.system.processes import (
    ProcInfo,
    command_is_our_app,
    kill_tree,
    list_processes,
    pid_alive,
    sweep_orphan_bridges,
    sweep_orphan_mcp,
    sweep_recorded,
)
from bridge.system.running_cards import arm_close_cards, clear_close_cards

WAIT_STOP_SEC = 15.0
WAIT_START_SEC = 20.0
WAIT_CALLER_SEC = 10.0
NOTICE_TEXT = "飞书桥已重新启动。"


def is_feishu_app_command(command: str) -> bool:
    return command_is_our_app(command)


def app_roots(procs: list[ProcInfo]) -> list[ProcInfo]:
    apps = [proc for proc in procs if is_feishu_app_command(proc.cmdline)]
    pids = {proc.pid for proc in apps}
    return [proc for proc in apps if proc.ppid not in pids]


def in_handoff(argv: list[str]) -> bool:
    return "--detached" not in argv


def caller_pid_from_argv(argv: list[str]) -> int:
    if "--detached" not in argv:
        return 0
    index = argv.index("--detached")
    if index + 1 >= len(argv):
        return 0
    raw = argv[index + 1]
    if raw.isdigit():
        return int(raw)
    return 0


def detached_command(executable: str, script: str, caller_pid: int) -> str:
    return subprocess.list2cmdline([executable, script, "--detached", str(caller_pid)])


def kill_is_blocked(
    rows: dict[int, tuple[int, str]],
    start_pid: int,
    caller_pid: int,
    *,
    caller_alive: bool,
) -> bool:
    """自己仍挂在 app.py 下面，或进程表里找不到自己时，不能结束旧桥。"""
    if start_pid not in rows:
        return True
    current = rows[start_pid][0]
    seen = {start_pid}
    saw_living = False
    hops = 0
    while current > 0 and current not in seen and hops < 30:
        if caller_pid and current == caller_pid and caller_alive:
            return True
        if current not in rows:
            return False
        saw_living = True
        ppid, command = rows[current]
        if command_is_our_app(command):
            return True
        seen.add(current)
        current = ppid
        hops += 1
    return not saw_living


def notice_text(items: list[str]) -> str:
    shown = [item for item in items if item]
    if not shown:
        return NOTICE_TEXT
    return NOTICE_TEXT + "新进程：" + "、".join(shown) + "。"


def _creation_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0


def _temp_dir() -> Path:
    return bridge_temp_dir()


def _log_path() -> Path:
    return _temp_dir() / "restart_last.txt"


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except Exception:
            pass


def _log(message: str) -> None:
    text = str(message).rstrip()
    try:
        print(text)
    except Exception:
        pass
    try:
        path = _log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def _process_table() -> dict[int, tuple[int, str]]:
    return {proc.pid: (proc.ppid, proc.cmdline) for proc in list_processes()}


def _restarter_executable() -> str:
    current = Path(sys.executable)
    if current.name.lower() == "python.exe":
        windowed = current.with_name("pythonw.exe")
        if windowed.is_file():
            return str(windowed)
    return str(current)


def _spawn_detached(caller_pid: int) -> int:
    inner = detached_command(
        _restarter_executable(),
        str(ROOT / "restart_app.py"),
        caller_pid,
    )
    temp = os.environ.get("TEMP") or os.environ.get("TMP") or ""
    if temp:
        command = subprocess.list2cmdline(
            ["cmd.exe", "/d", "/c", f'set "TEMP={temp}"&& set "TMP={temp}"&& {inner}']
        )
    else:
        command = inner
    script = (
        "$ErrorActionPreference='Stop';"
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{ CommandLine = $env:RESTART_CMD };"
        "if ($null -eq $r -or [int]$r.ReturnValue -ne 0) { exit 1 };"
        "Write-Output ([int]$r.ProcessId)"
    )
    env = os.environ.copy()
    env["RESTART_CMD"] = command
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=_creation_flags(),
            env=env,
            cwd=str(ROOT),
        )
    except Exception as exc:
        _log(f"转到进程树外失败：{exc}")
        return 0
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        _log("转到进程树外失败。" + (detail[-300:] if detail else ""))
        return 0
    for line in reversed((completed.stdout or "").splitlines()):
        raw = line.strip()
        if raw.isdigit():
            return int(raw)
    _log("转到进程树外失败：没有得到新进程号。")
    return 0


def _handoff() -> int:
    spawned = _spawn_detached(os.getpid())
    if spawned <= 0:
        _log("没能把重启转到进程树外面，没有结束现有飞书桥。")
        return 1
    _log(f"已转到独立进程 {spawned}，即将结束旧飞书桥并重新打开。")
    return 0


def _wait_until_pid_gone(pid: int, timeout: float = WAIT_CALLER_SEC) -> bool:
    if pid <= 0:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def _running_apps() -> list[ProcInfo]:
    me = os.getpid()
    return [proc for proc in list_processes() if proc.pid != me and is_feishu_app_command(proc.cmdline)]


def _wait_until_stopped() -> bool:
    deadline = time.monotonic() + WAIT_STOP_SEC
    while time.monotonic() < deadline:
        if not _running_apps():
            return True
        time.sleep(0.3)
    return not _running_apps()


def _start_app() -> None:
    subprocess.Popen(
        [str(ROOT / ".venv" / "Scripts" / "pythonw.exe"), str(ROOT / "app.py")],
        cwd=str(ROOT),
        creationflags=_creation_flags(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def holds_run_lock(fresh: list[ProcInfo], holder: int) -> bool:
    """新进程里有一个是运行锁的持有者，才算这一份真的起来了。

    只看到进程不够：锁还被占着时，新进程会弹「已经在运行」然后退出。非 Windows 上没有这把锁，不看。
    """
    if os.name != "nt":
        return True
    return holder > 0 and holder in {proc.pid for proc in fresh}


def _wait_until_started(old_pids: set[int]) -> list[ProcInfo]:
    deadline = time.monotonic() + WAIT_START_SEC
    while time.monotonic() < deadline:
        fresh = [proc for proc in _running_apps() if proc.pid not in old_pids]
        if fresh:
            return fresh
        time.sleep(0.4)
    return []


def _wait_for_run_lock(old_pids: set[int]) -> bool:
    """等新进程里有一个拿到运行锁。进程表每次重看：py 启动器先出现，真正占锁的 pythonw 晚一步。"""
    from bridge.system import single_instance

    deadline = time.monotonic() + WAIT_START_SEC
    while time.monotonic() < deadline:
        fresh = [proc for proc in _running_apps() if proc.pid not in old_pids]
        if holds_run_lock(fresh, single_instance.holder_pid()):
            return True
        time.sleep(0.4)
    return False


def _discard_stale_notice() -> None:
    try:
        (_temp_dir() / "restart_notice.json").unlink(missing_ok=True)
    except OSError:
        pass


def _publish_notice(text: str) -> None:
    folder = _temp_dir()
    chat_file = folder / "restart_notify_chat.txt"
    if not chat_file.is_file():
        return
    try:
        chat_id = chat_file.read_text(encoding="utf-8").strip()
    except OSError:
        return
    try:
        chat_file.unlink()
    except OSError:
        pass
    if not chat_id.startswith("oc_") or any(ch.isspace() for ch in chat_id):
        return
    extra_path = folder / "restart_notice_extra.txt"
    extra = ""
    if extra_path.is_file():
        try:
            extra = extra_path.read_text(encoding="utf-8").strip()
            extra_path.unlink()
        except OSError:
            extra = ""
    if extra:
        text = text + "\n" + extra
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "restart_notice.json").write_text(
            json.dumps({"chat_id": chat_id, "text": text}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as exc:
        _log(f"重启通知没写上：{exc}")
        return
    _log("已写下重启完成通知")


def _stop_and_start() -> int:
    _discard_stale_notice()
    old = _running_apps()
    old_pids = {proc.pid for proc in old}
    roots = app_roots(old)
    armed = False
    if roots:
        # 丢弃旧通知已经做过。标记放在杀进程之前；杀不掉时再清掉，避免下次普通启动误改仍在跑的卡片。
        arm_close_cards()
        armed = True
        _log("结束现有飞书桥：" + "、".join(f"{proc.pid} {proc.name}" for proc in roots))
        try:
            for proc in roots:
                kill_tree(proc.pid)
        except Exception:
            clear_close_cards()
            raise
    else:
        _log("没有正在运行的 app.py")
    leftover = sweep_recorded() + sweep_orphan_bridges() + sweep_orphan_mcp()
    if leftover:
        _log(f"已结束旧桥留下的进程：{sorted(set(leftover))}")
    if not _wait_until_stopped():
        if armed:
            clear_close_cards()
        left = "、".join(str(proc.pid) for proc in _running_apps())
        _log(f"旧进程还在：{left}。没有启动新的。")
        _publish_notice("飞书桥没有重新打开，旧进程还在。")
        return 1
    _start_app()
    started = _wait_until_started(old_pids)
    if not started:
        _log("启动命令已发出，但没有看到新的 app.py。")
        _publish_notice("飞书桥已关掉，但没有看到新的 app.py。")
        return 1
    labels = [f"{proc.pid} {proc.name}" for proc in started]
    if not _wait_for_run_lock(old_pids):
        # 不写「已重新启动」：说明里让人用那一行判断重启完成。
        _log("新的 app.py 起来了，但没有拿到运行锁，不算重启完成：" + "、".join(labels))
        _publish_notice("飞书桥的新进程没有拿到运行锁，可能没有真正启动。")
        return 1
    _log("已重新启动：" + "、".join(labels))
    _publish_notice(notice_text(labels))
    return 0


def main() -> int:
    _configure_stdio()
    if in_handoff(sys.argv):
        return _handoff()
    try:
        _log_path().write_text("", encoding="utf-8")
    except OSError:
        pass
    caller = caller_pid_from_argv(sys.argv)
    if caller > 0 and not _wait_until_pid_gone(caller):
        _log("原重启进程还在，没有结束现有飞书桥。")
        return 1
    caller_alive = caller > 0 and pid_alive(caller)
    rows = _process_table()
    if kill_is_blocked(rows, os.getpid(), caller, caller_alive=caller_alive):
        _log("重启进程仍在飞书桥进程树里，或查不到自身进程，没有结束现有飞书桥。")
        return 1
    return _stop_and_start()
