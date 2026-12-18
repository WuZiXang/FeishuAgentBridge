"""Codex 后端：每一轮起一个 `codex exec --json` 进程，按对话号续聊。

对外的方法和 CursorRuntime 同名同义，飞书那一侧不用分辨后端。差别只有三处：
- 没有常驻进程。start / stop 只管本机工具口子。
- 对话号前面带 `codex:`，桥靠它分清这条对话归谁。
- 飞书侧的工具经 MCP 交给 codex，见 toolhost.py 和 mcp_shim.py。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable, Collection

from bridge.codex.events import TurnState, apply_event, format_usage, parse_line
from bridge.codex.locate import CODEX_PREFIX, find_codex, list_models, thread_of
from bridge.codex.toolhost import ToolHost
from bridge.config import AppConfig, console_python, normalize_codex_fast
from bridge.prompts import CATALOG_HINT
from bridge.system.processes import kill_tree
from bridge.codex.workspace import BRIDGE_MCP_NAME, agent_environment, workspace_mcp_specs

LogFn = Callable[[str], None]

# 和 Cursor 后端同样的上限：这么久没有任何事件，或这一轮总时长超过上限，就自动停止。
TURN_IDLE_LIMIT_SEC = 90 * 60
TURN_MAX_SEC = 6 * 60 * 60
WATCHDOG_TICK_SEC = 30.0
PIPE_CHUNK = 64 * 1024
PIPE_POLL_SEC = 0.04
STDERR_TAIL_BYTES = 8192
# 飞书侧工具可能需要读取较长的群历史。codex 默认的工具超时太短。
TOOL_TIMEOUT_SEC = 840
MCP_STARTUP_TIMEOUT_SEC = 60
SHIM_PATH = Path(__file__).resolve().with_name("mcp_shim.py")
_UTF8_ENV = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}


def _read_pipe(stream: BinaryIO, size: int) -> bytes:
    if stream.closed or size == 0:
        return b""
    try:
        data = os.read(stream.fileno(), size)
    except BlockingIOError:
        return b""  # 写端还开着，稍后再读。
    if not data:
        stream.close()
    return data


def _remaining_output(stream: BinaryIO) -> bytes:
    """主进程已退出。只取此刻留在管道里的字节，后台进程仍可能继续写。"""
    if stream.closed:
        return b""
    fd = stream.fileno()
    if os.name == "nt":
        import _winapi
        import msvcrt

        try:
            available, _ = _winapi.PeekNamedPipe(msvcrt.get_osfhandle(fd), 0)
        except BrokenPipeError:
            return b""
    else:
        import array
        import fcntl
        import termios

        count = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, count)
        available = count[0]
    tail = bytearray()
    while len(tail) < available:
        chunk = _read_pipe(stream, min(PIPE_CHUNK, available - len(tail)))
        if not chunk:
            break
        tail.extend(chunk)
    return bytes(tail)


def toml_value(value: Any) -> str:
    """-c 后面的值按 TOML 解析。字符串和数组用 JSON 写法，表用内联表。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        inner = ",".join(f"{json.dumps(str(key))}={toml_value(item)}" for key, item in value.items())
        return "{" + inner + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(toml_value(item) for item in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def mcp_overrides(name: str, spec: dict[str, Any]) -> list[str]:
    """一台 stdio MCP 写成若干个 -c。"""
    base = f"mcp_servers.{name}"
    args = ["-c", f"{base}.command={toml_value(spec['command'])}"]
    if spec.get("args"):
        args += ["-c", f"{base}.args={toml_value(list(spec['args']))}"]
    if spec.get("env"):
        args += ["-c", f"{base}.env={toml_value(dict(spec['env']))}"]
    if spec.get("cwd"):
        args += ["-c", f"{base}.cwd={toml_value(spec['cwd'])}"]
    for key in ("startup_timeout_sec", "tool_timeout_sec"):
        if spec.get(key):
            args += ["-c", f"{base}.{key}={toml_value(spec[key])}"]
    return args


class CodexRuntime:
    def __init__(self, config: AppConfig, log: LogFn | None = None) -> None:
        self.config = config
        self._log = log or (lambda _msg: None)
        self._host = ToolHost(self._emit)
        self._guard = threading.Lock()
        self._procs: dict[str, subprocess.Popen] = {}
        # 已经进了 send、还没结束的对话。进程起来之前来的停止靠它认出这一轮。
        self._open: set[str] = set()
        self._cancelled: set[str] = set()
        self._gate_slots: dict[str, dict[str, Any]] = {}
        self._last_usage: dict[str, str] = {}
        self._stopping = False

    def _emit(self, message: str) -> None:
        self._log(message)

    # ---- 生命周期 ----

    @property
    def started(self) -> bool:
        return (not self._stopping) and self.binary() is not None

    def binary(self) -> Path | None:
        return find_codex(str(getattr(self.config, "codex_bin", "") or ""))

    def start(self) -> None:
        self._stopping = False
        binary = self.binary()
        if binary is None:
            self._emit("没有找到 codex 命令行，绑定了 Codex 的对话会报错。装好桌面版或把路径写进 config.json 的 codex_bin")
            return
        self._host.start()
        self._emit(f"Codex 后端可用：{binary}")

    def request_stop(self) -> None:
        self._stopping = True

    def stop(self) -> None:
        self.request_stop()
        with self._guard:
            procs = list(self._procs.items())
        for chat_key, proc in procs:
            self._kill(chat_key, proc)
        self._host.stop()

    # ---- 运行状态 ----

    def is_running(self, chat_key: str) -> bool:
        with self._guard:
            return chat_key in self._procs

    def request_cancel(self, chat_key: str, *, wait: bool = True) -> bool:
        chat_key = (chat_key or "").strip()
        with self._guard:
            proc = self._procs.get(chat_key)
            if proc is None and chat_key not in self._open:
                return False
            self._cancelled.add(chat_key)
        slot = self._gate_slots.get(chat_key)
        event = getattr((slot or {}).get("gate"), "stop_event", None)
        if event is not None:
            event.set()
        if proc is None:
            # 这一轮已经交过来，codex 进程还没起。记下停止，进程不再拉起；刚拉起的会立刻结束。
            self._emit(f"已记下停止，Codex 这一轮不再继续 chat={chat_key}")
            return True
        if wait:
            self._kill(chat_key, proc)
        else:
            threading.Thread(target=self._kill, args=(chat_key, proc), name="codex_cancel", daemon=True).start()
        return True

    def _kill(self, chat_key: str, proc: subprocess.Popen) -> None:
        try:
            kill_tree(proc.pid)
            self._emit(f"已停止 Codex 这一轮 chat={chat_key}")
        except Exception as exc:
            self._emit(f"停止 Codex 这一轮失败 chat={chat_key}: {exc}")

    # ---- 命令行 ----

    def _mcp_args(
        self,
        workspace: Path,
        token: str,
        caps: Collection[str] | None = None,
        *,
        read_only: bool = False,
    ) -> list[str]:
        python = console_python(sys.executable)
        args = mcp_overrides(
            BRIDGE_MCP_NAME,
            {
                "command": python,
                "args": [str(SHIM_PATH)],
                "env": {
                    **_UTF8_ENV,
                    "FEISHU_BRIDGE_TOOL_URL": self._host.url,
                    "FEISHU_BRIDGE_TOOL_TOKEN": token,
                },
                "startup_timeout_sec": MCP_STARTUP_TIMEOUT_SEC,
                "tool_timeout_sec": TOOL_TIMEOUT_SEC,
            },
        )
        servers = workspace_mcp_specs(
            workspace, enabled=self.config.workspace_mcp, caps=caps, restricted=read_only
        )
        for name, spec in servers.items():
            args += mcp_overrides(name, spec)
        return args

    def _command(
        self,
        binary: Path,
        *,
        thread: str,
        mode: str,
        model_id: str,
        effort: str,
        image_paths: list[str],
        mcp_args: list[str],
        fast: str = "",
        read_only: bool = True,
        outbox: Path | None = None,
    ) -> list[str]:
        del mode
        # --sandbox 属于 exec，必须写在 resume 子命令之前。
        cmd = [str(binary), "exec", "--sandbox", "read-only" if read_only else "workspace-write"]
        if outbox is not None and not read_only:
            cmd += ["--add-dir", str(outbox)]
        if thread:
            cmd += ["resume", thread]
        cmd += ["--json", "--skip-git-repo-check", "--ignore-user-config"]
        if model_id:
            cmd += ["-m", model_id]
        if effort:
            cmd += ["-c", f"model_reasoning_effort={toml_value(effort)}"]
        speed = normalize_codex_fast(fast) or normalize_codex_fast(self.config.codex_fast)
        accelerated = speed in {"true", "ultrafast"}
        # 两套开关独立控制。标准档同时关闭，防止 exec resume 沿用旧对话的加速档位。
        cmd += ["-c", f"features.fast_mode={str(accelerated).lower()}"]
        cmd += ["-c", f"features.ultrafast_mode={str(speed == 'ultrafast').lower()}"]
        if accelerated:
            tier = "ultrafast" if speed == "ultrafast" else "fast"
            cmd += ["-c", f"service_tier={toml_value(tier)}"]
        for path in image_paths:
            cmd.append(f"--image={path}")
        cmd += mcp_args
        cmd.append("-")
        return cmd

    # ---- 一轮 ----

    def send(
        self,
        prompt: str,
        *,
        agent_id: str | None = None,
        name: str | None = None,
        workspace: Path | None = None,
        image_paths: list[str] | None = None,
        chat_key: str | None = None,
        mode: str = "agent",
        model_id: str | None = None,
        gate: Any = None,
        on_progress: Callable[[str], None] | None = None,
        on_bind_workspace: Callable[[str], str] | None = None,
        on_bind_group_default: Callable[[str], str] | None = None,
        on_set_reply_mode: Callable[[str], str] | None = None,
        on_open_topic: Callable[[], str] | None = None,
        on_read_group_history: Callable[..., str] | None = None,
        on_download_history_media: Callable[[Any], str] | None = None,
        on_chat_name: Callable[[], str] | None = None,
        on_bind_chat_agent: Callable[..., str] | None = None,
        on_register_user: Callable[..., str] | None = None,
        on_chat_members: Callable[[], str] | None = None,
        on_get_chat_memory: Callable[[], str] | None = None,
        on_set_chat_memory: Callable[[str], str] | None = None,
        preamble: str | None = None,
        catalog_hint: bool = True,
        tool_names: Collection[str] | None = None,
        effort: str = "",
        fast: str = "",
        caps: Collection[str] | None = None,
        extra_slot: dict[str, Any] | None = None,
        one_shot: bool = False,
        resume_only: bool = False,
        read_only: bool = False,
        read_only_mcp: bool = False,
        outbox: Path | None = None,
    ) -> dict[str, Any]:
        del name
        from bridge.cursor.tools import _interaction_tools

        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("prompt 不能为空")
        binary = self.binary()
        if binary is None:
            raise RuntimeError("没有找到 codex 命令行。装好 Codex 桌面版，或把路径写进 config.json 的 codex_bin")
        mode = "agent"
        read_only = read_only or "edit_other_files" not in (caps or ())
        workspace = Path(workspace or self.config.workspace)
        chat_key = (chat_key or "").strip()
        missing_images = [str(path) for path in image_paths or [] if not Path(path).is_file()]
        if missing_images:
            raise FileNotFoundError("视觉输入文件不存在：" + "；".join(missing_images))
        images = [str(path) for path in image_paths or []]
        slot: dict[str, Any] = {
            "gate": gate,
            "bind_workspace": on_bind_workspace,
            "bind_group_default": on_bind_group_default,
            "set_reply_mode": on_set_reply_mode,
            "open_topic": on_open_topic,
            "read_group_history": on_read_group_history,
            "download_history_media": on_download_history_media,
            "chat_name": on_chat_name,
            "bind_chat_agent": on_bind_chat_agent,
            "register_user": on_register_user,
            "chat_members": on_chat_members,
            "chat_memory_get": on_get_chat_memory,
            "chat_memory_set": on_set_chat_memory,
        }
        slot.update(extra_slot or {})
        if chat_key:
            self._gate_slots[chat_key] = slot
        thread = thread_of(agent_id)
        if resume_only and not thread:
            raise ValueError("缺少可继续的原对话")
        tools = _interaction_tools(slot, tool_names)
        token = self._host.open_turn(tools)
        started = time.monotonic()
        stop_event = getattr(gate, "stop_event", None)
        try:
            if chat_key:
                with self._guard:
                    self._open.add(chat_key)
                    # 上一轮留下的停止不算这一轮的。
                    self._cancelled.discard(chat_key)
            state = TurnState()
            timed_out = ""
            code = 0
            stderr = ""
            cancelled = False
            created = not thread
            for attempt in (1, 2):
                if attempt > 1:
                    self._host.close_turn(token)
                    token = self._host.open_turn(tools)
                mcp_args = self._mcp_args(workspace, token, caps, read_only=read_only or read_only_mcp)
                created = not thread
                # 进程还没起就被停止：不再拉起。
                cancelled = self._take_cancelled(chat_key) or bool(stop_event is not None and stop_event.is_set())
                if cancelled:
                    break
                prefix = (preamble or "").strip()
                if catalog_hint and created:
                    prefix = CATALOG_HINT + prefix
                full_prompt = f"{prefix}\n\n{prompt}" if prefix else prompt
                cmd = self._command(
                    binary,
                    thread=thread,
                    mode=mode,
                    model_id=(model_id or "").strip(),
                    effort=(effort or "").strip(),
                    image_paths=images,
                    mcp_args=mcp_args,
                    outbox=outbox,
                    read_only=read_only,
                    fast=fast,
                )
                self._emit(f"Codex 开始 chat={chat_key or '-'} 方式={'新建' if created else '续接'} 工作区={workspace}")
                state, code, stderr, timed_out = self._run_process(cmd, full_prompt, workspace, chat_key, on_progress)
                cancelled = self._take_cancelled(chat_key)
                if timed_out and state.completed and not state.error:
                    # 看门狗判定的同一刻这一轮正常结束了。结果是完整的，不能说成超时停止。和 Cursor 后端一致。
                    timed_out = ""
                    code = 0
                if cancelled or timed_out:
                    break
                # 续不上：对话记录不在这台机器上了。没有任何输出时按新对话重来一次。
                if (not resume_only and attempt == 1 and thread and code != 0 and not state.messages
                        and not state.completed and not state.turn_started):
                    self._emit(f"Codex 续不上这条对话，改为新开 thread={thread} 退出码={code}")
                    thread = ""
                    continue
                break
            duration_ms = int((time.monotonic() - started) * 1000)
            final_thread = state.thread_id or thread
            final_id = f"{CODEX_PREFIX}{final_thread}" if final_thread else ""
            usage_text = format_usage(state.usage)
            if final_id and usage_text and not one_shot:
                self._last_usage[final_id] = usage_text
            reply = state.reply
            if cancelled or timed_out:
                status = "cancelled"
            elif state.completed and not state.error and code == 0:
                status = "finished"
            else:
                # stderr 可能包含 MCP 命令行和凭据，不写入聊天或日志。
                detail = state.error.replace(token, "***") or f"退出码 {code}"
                if not state.messages:
                    raise RuntimeError(f"Codex 运行失败: {detail}")
                # 失败前已经写出了正文。正文照样交回去，后面注明失败，不能只剩一句「处理失败」。
                status = "error"
                reply = f"{reply.rstrip()}\n\nCodex 运行失败: {detail}"
            self._emit(f"Codex 运行完成 agent_id={final_id} status={status} duration_ms={duration_ms}")
            return {
                "ok": status == "finished",
                "created": created,
                "agent_id": final_id,
                "run_id": "",
                "status": status,
                "result": reply,
                "saw_output": bool(state.messages),
                "duration_ms": duration_ms,
                "workspace": str(workspace),
                "usage_text": usage_text,
                "mode": mode,
                "timed_out": timed_out,
            }
        finally:
            self._host.close_turn(token)
            if chat_key:
                with self._guard:
                    self._open.discard(chat_key)
                    self._cancelled.discard(chat_key)
            if chat_key and self._gate_slots.get(chat_key) is slot:
                self._gate_slots.pop(chat_key, None)

    def _take_cancelled(self, chat_key: str) -> bool:
        with self._guard:
            if chat_key in self._cancelled:
                self._cancelled.discard(chat_key)
                return True
        return False

    def _run_process(
        self,
        cmd: list[str],
        prompt: str,
        workspace: Path,
        chat_key: str,
        on_progress: Callable[[str], None] | None,
    ) -> tuple[TurnState, int, str, str]:
        flags = 0
        if os.name == "nt":
            flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) | int(
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        proc = subprocess.Popen(
            cmd,
            env=agent_environment(os.environ),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(workspace),
            creationflags=flags,
        )
        if chat_key:
            with self._guard:
                self._procs[chat_key] = proc
                early_stop = chat_key in self._cancelled
            if early_stop:
                # 停止落在「看过没有停止」和「进程进表」之间。
                self._kill(chat_key, proc)
        state = TurnState()
        activity = {"at": time.monotonic(), "timed_out": ""}
        stderr_tail = bytearray()
        pending_line = bytearray()
        done = threading.Event()

        def consume_stdout(chunk: bytes, *, final: bool = False) -> str:
            pending_line.extend(chunk)
            if not final and b"\n" not in chunk:
                return ""
            lines = pending_line.split(b"\n")
            pending_line.clear()
            if not final:
                pending_line.extend(lines.pop())
            progress = ""
            for line in lines:
                event = parse_line(line.decode("utf-8", "replace"))
                if event is not None:
                    activity["at"] = time.monotonic()
                    progress = apply_event(state, event) or progress
            return progress

        def watchdog() -> None:
            begun = time.monotonic()
            while not done.wait(WATCHDOG_TICK_SEC):
                if proc.poll() is not None:
                    return
                now = time.monotonic()
                if now - activity["at"] > TURN_IDLE_LIMIT_SEC:
                    activity["timed_out"] = f"超过 {TURN_IDLE_LIMIT_SEC // 60} 分钟没有任何进展"
                elif now - begun > TURN_MAX_SEC:
                    activity["timed_out"] = f"这一轮超过 {TURN_MAX_SEC // 3600} 小时"
                else:
                    continue
                self._kill(chat_key, proc)
                return

        watch = threading.Thread(target=watchdog, name="codex_watchdog", daemon=True)
        watch.start()
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                os.set_blocking(stream.fileno(), False)
            remaining_prompt = memoryview(prompt.encode("utf-8"))
            while (code := proc.poll()) is None:
                written = 0
                if not proc.stdin.closed:
                    try:
                        written = os.write(proc.stdin.fileno(), remaining_prompt[:PIPE_CHUNK])
                    except BlockingIOError:
                        pass
                    except OSError:
                        # CLI 可以提前关闭输入，Windows 的 os.write 此时也可能报 EINVAL。
                        # 继续收它已经写出或即将写出的结果。
                        proc.stdin.close()
                    remaining_prompt = remaining_prompt[written:]
                    if not remaining_prompt:
                        proc.stdin.close()

                stdout = _read_pipe(proc.stdout, PIPE_CHUNK)
                stderr = _read_pipe(proc.stderr, PIPE_CHUNK)
                stderr_tail.extend(stderr)
                del stderr_tail[:-STDERR_TAIL_BYTES]
                progress = consume_stdout(stdout)
                if progress and on_progress is not None and proc.poll() is None:
                    try:
                        on_progress(progress)
                    except Exception as exc:
                        self._emit(f"更新进度失败: {exc}")
                if not (stdout or stderr or written):
                    time.sleep(PIPE_POLL_SEC)

            # 先收齐 CLI 已写出的数据，再交给 send 判定状态。这里无需再刷进度卡。
            stdout = _remaining_output(proc.stdout)
            consume_stdout(stdout, final=True)
            stderr_tail.extend(_remaining_output(proc.stderr))
            del stderr_tail[:-STDERR_TAIL_BYTES]
        except OSError as exc:
            state.error = state.error or f"读取 Codex 进程管道失败（errno={exc.errno}）"
            if proc.poll() is None:
                self._kill(chat_key, proc)
            code = proc.wait()
        finally:
            done.set()
            if chat_key:
                with self._guard:
                    if self._procs.get(chat_key) is proc:
                        self._procs.pop(chat_key, None)
            if proc.poll() is None:
                self._kill(chat_key, proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()
            watch.join()
        return state, int(code), stderr_tail.decode("utf-8", "replace"), str(activity["timed_out"])

    # ---- 其它和 Cursor 后端同名的方法 ----

    def list_model_lines(self) -> list[str]:
        lines = []
        for item in list_models():
            efforts = f"（思考强度：{item['efforts']}，默认 {item['default_effort']}）" if item["efforts"] else ""
            lines.append(f"{item['id']}  {item['name']}{efforts}")
        return lines

    def usage_text(self, agent_id: str, workspace: Path | None = None) -> str:
        del workspace
        return self._last_usage.get(str(agent_id or ""), "") or "Codex 这条对话还没有记下用量。跑完一轮后再看。"

    def reload_agent(self, agent_id: str, workspace: Path | None = None) -> None:
        # 每一轮都是新进程，规则和 MCP 本来就每轮重读，没有要重载的东西。
        del agent_id, workspace

    def list_transcript(self, agent_id: str, workspace: Path | None = None) -> list[dict[str, Any]]:
        del agent_id, workspace
        return []

    def delete(self, agent_id: str) -> str:
        """桥这边不再续这条对话。codex 自己存的记录留在本机，不去删。"""
        self._last_usage.pop(str(agent_id or ""), None)
        return str(agent_id or "")
