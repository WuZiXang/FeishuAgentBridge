from __future__ import annotations

import os
import queue
import threading
import time
from pathlib import Path

from bridge.codex.workspace import agent_environment


def _windows_bridge_argv(argv: list[str]) -> list[str]:
    if not argv:
        return argv
    launcher = Path(argv[0])
    if launcher.suffix.lower() != ".cmd":
        return argv
    node = launcher.with_name("node.exe")
    script = launcher.parent.parent / "dist" / "bin" / "cursor-sdk-bridge.js"
    if node.is_file() and script.is_file():
        return [str(node), str(script), *argv[1:]]
    return argv


def _patch_windows_bridge_discovery() -> None:
    """cursor-sdk 在 Windows 上用 select() 读管道，会报 WinError 10038。"""
    if os.name != "nt":
        return

    import subprocess

    import cursor_sdk._bridge as bridge_mod

    if getattr(bridge_mod, "_feishu_bridge_windows_discovery_patched", False):
        return

    original_popen = bridge_mod.subprocess.Popen
    original_env = bridge_mod._bridge_subprocess_env

    def _bridge_env():
        return agent_environment(original_env())

    bridge_mod._bridge_subprocess_env = _bridge_env

    def _popen_hidden(*args, **kwargs):
        argv = args[0] if args else kwargs.get("args")
        if isinstance(argv, (list, tuple)):
            rewritten = _windows_bridge_argv([str(item) for item in argv])
            if args:
                args = (rewritten, *args[1:])
            else:
                kwargs["args"] = rewritten
        flags = int(kwargs.get("creationflags") or 0)
        kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        startupinfo = kwargs.get("startupinfo") or subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
        kwargs["startupinfo"] = startupinfo
        return original_popen(*args, **kwargs)

    # 只替换 SDK 模块持有的引用，避免影响其他后端和应用的子进程。
    class BridgeSubprocess:
        Popen = staticmethod(_popen_hidden)

        def __getattr__(self, name):
            return getattr(subprocess, name)

    bridge_mod.subprocess = BridgeSubprocess()

    parse_discovery_line = bridge_mod.parse_discovery_line
    CursorSDKError = bridge_mod.CursorSDKError

    def _read_discovery_windows(process, timeout: float, lines=None):
        """1.5.0 起发现行之后的输出要留在 lines 里，交给 SDK 自己的 stderr 线程。

        按字节读管道，不用 select()。读到发现行就停，避免和后面的线程抢同一条管道。
        """
        from cursor_sdk._bridge_stderr import StderrLines

        if process.stderr is None:
            raise CursorSDKError("Bridge process stderr is unavailable")

        buffered = lines if lines is not None else StderrLines()
        binary = getattr(process.stderr, "buffer", process.stderr)
        read = getattr(binary, "read1", binary.read)
        done: queue.Queue[tuple[str, object]] = queue.Queue()

        def _reader() -> None:
            collected: list[str] = []
            try:
                while True:
                    chunk = read(8192)
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    if not chunk:
                        last = buffered.finish()
                        if last is not None:
                            collected.append(last)
                            discovery = parse_discovery_line(last)
                            if discovery is not None:
                                done.put(("ok", discovery))
                                return
                        exit_code = process.poll()
                        detail = "".join(collected)
                        if exit_code is not None:
                            done.put((
                                "err",
                                CursorSDKError(
                                    "Bridge exited before discovery with status "
                                    f"{exit_code}: {detail}"
                                ),
                            ))
                        else:
                            done.put((
                                "err",
                                CursorSDKError("Bridge exited before discovery: " + detail),
                            ))
                        return
                    buffered.feed(chunk)
                    while (line := buffered.pop_line()) is not None:
                        collected.append(line)
                        discovery = parse_discovery_line(line)
                        if discovery is not None:
                            done.put(("ok", discovery))
                            return
            except BaseException as exc:
                done.put(("err", CursorSDKError(f"Bridge discovery failed: {exc}")))

        threading.Thread(
            target=_reader, name="cursor-sdk-bridge-discovery", daemon=True
        ).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                kind, payload = done.get(timeout=0.1)
            except queue.Empty:
                exit_code = process.poll()
                if exit_code is None:
                    continue
                try:
                    kind, payload = done.get(timeout=0.5)
                except queue.Empty:
                    raise CursorSDKError(
                        f"Bridge exited before discovery with status {exit_code}:"
                    )
            if kind == "err":
                assert isinstance(payload, BaseException)
                raise payload
            return payload
        raise CursorSDKError("Timed out waiting for bridge discovery")

    bridge_mod._read_discovery = _read_discovery_windows
    bridge_mod._feishu_bridge_windows_discovery_patched = True
