from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable, Collection

from bridge.codex.workspace import workspace_mcp_specs
from bridge.config import AppConfig, normalize_fast
from bridge.cursor.messages import (
    ReplyAssembler,
    _assistant_text,
    _collect_texts,
    _format_usage,
    _progress_line,
    _tool_line,
    _tool_step,
    select_formal_reply,
    step_goal,
    tool_line_is_bare,
)
from bridge.cursor.sdk_patch import _patch_windows_bridge_discovery
from bridge.cursor.tools import _interaction_tools
from bridge.paths import BRIDGE_STATE_DIR
from bridge.prompts import CATALOG_HINT
from bridge.system.processes import (
    bridge_pids_from_client,
    kill_tree,
    remember_tree,
    sweep_orphan_bridges,
    sweep_orphan_mcp,
    sweep_recorded,
)

LogFn = Callable[[str], None]

# SDK 使用内置工具白名单。飞书交互由本轮注册的自定义工具处理。
READ_TOOLS = ("read", "ls", "grep", "glob", "mcp")

MAINTENANCE_INTERVAL_SEC = 60.0
MODEL_CATALOG_CACHE_SEC = 300.0
# 看门狗：流里这么久没有任何事件，或这一轮总时长超过上限，就自动停止，避免卡死后整条对话一直排队。
# 模型只是慢、长时间不推事件时继续等。SDK 默认的流读取超时是 600 秒，启动后会关掉，不拿它截断这一轮。
TURN_IDLE_LIMIT_SEC = 90 * 60
TURN_MAX_SEC = 6 * 60 * 60
WATCHDOG_TICK_SEC = 30.0
# 缓存的对话句柄空闲这么久就关掉，它拉起的 MCP 跟着退出；下一轮按 agent_id 续上。
AGENT_IDLE_CLOSE_SEC = 30 * 60

PROGRESS_INTERVAL_SEC = 2.0


def _is_unknown_agent(exc: BaseException) -> bool:
    """当前 bridge 进程的内存里没有这个对话。磁盘上的记录还在时，丢掉句柄再续可以接上。"""
    return "unknown agent" in str(exc).lower()


def _is_bridge_timeout(exc: BaseException) -> bool:
    """本地 bridge 进程没有应答。创建、续接、关闭这类请求本该立刻返回，等到超时说明它卡死了。"""
    return "bridge request timed out" in str(exc).lower()


def _wait_out_slow_model(client: Any) -> None:
    """关掉 Send 流的读超时。创建、续聊、取消仍用 SDK 的 unary 超时。"""
    transport = getattr(client, "_transport", None)
    if transport is not None and hasattr(transport, "stream_timeout"):
        transport.stream_timeout = None


class CursorRuntime:
    def __init__(self, config: AppConfig, log: LogFn | None = None) -> None:
        self.config = config
        self._log = log or (lambda _msg: None)
        self._client = None
        self._lock = threading.RLock()
        self._bridge_pids: set[int] = set()
        self._stopping = False
        self._runs: dict[str, Any] = {}
        self._run_guard = threading.Lock()
        self._turn_seq: dict[str, int] = {}
        self._turn_open: set[str] = set()
        self._cancel_seq: dict[str, int] = {}
        self._live_agents: dict[str, Any] = {}
        self._live_tools: dict[str, tuple | None] = {}
        self._live_used: dict[str, float] = {}
        self._gate_slots: dict[str, dict[str, Any]] = {}
        self._maintenance_stop = threading.Event()
        self._maintenance_thread: threading.Thread | None = None
        self._recover_lock = threading.Lock()
        self._fast_options: tuple[float, dict[str, frozenset[str]]] = (0.0, {})

    @property
    def started(self) -> bool:
        return self._client is not None

    def _emit(self, message: str) -> None:
        self._log(message)

    def _runtime_log(self, message: str) -> None:
        """把创建、发送和模型第一条事件落到文件，窗口日志滚掉之后还能复查。"""
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + message
        self._emit(line)
        path = BRIDGE_STATE_DIR / "cursor_runtime.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            self._emit(f"写入运行日志失败: {exc}")

    def _remember_processes(self) -> None:
        if not self._bridge_pids:
            return
        try:
            remember_tree(set(self._bridge_pids))
        except Exception as exc:
            self._emit(f"记录 bridge 进程失败: {exc}")

    def _local_options(self, workspace: Path, custom_tools: dict[str, Any] | None = None):
        from cursor_sdk import LocalAgentOptions

        return LocalAgentOptions(
            cwd=str(workspace),
            # 不自动加载本机或工作区插件，按本轮权限显式传入 stdio MCP。
            setting_sources=[],
            auto_review=True,
            custom_tools=custom_tools,
        )

    def _model_selection(self, model_id: str | None = None, *, fast: str = ""):
        from cursor_sdk import ModelParameterValue, ModelSelection

        chosen = (model_id or self.config.model_id).strip()
        if not chosen:
            raise ValueError("启用 Cursor 需要填写 model_id")
        params = dict(self.config.model_params or {}) if chosen == self.config.model_id else {}
        preference = fast or self.config.cursor_fast
        if preference and (normalize_fast(params.get("fast")) or self._supports_fast_value(chosen, preference)):
            params["fast"] = preference
        return ModelSelection(
            id=chosen,
            params=tuple(ModelParameterValue(id=str(key), value=str(value)) for key, value in params.items()),
        )

    def _list_models(self):
        models = self._require_client().list_models(api_key=self.config.cursor_api_key)
        options = {
            model.id: frozenset(value.value for value in parameter.values)
            for model in models
            for parameter in getattr(model, "parameters", ())
            if parameter.id == "fast"
        }
        self._fast_options = (time.monotonic() + MODEL_CATALOG_CACHE_SEC, options)
        return models

    def _supports_fast_value(self, model_id: str, value: str) -> bool:
        expires, options = self._fast_options
        if time.monotonic() >= expires:
            try:
                self._list_models()
            except Exception as exc:
                self._emit(f"读取 Cursor 模型列表失败：{exc}")
                self._fast_options = (time.monotonic() + 30.0, options)
            _, options = self._fast_options
        return value in options.get(model_id, ())

    def _agent_options(
        self,
        workspace: Path,
        *,
        name: str | None = None,
        mode: str = "agent",
        tools: list[str] | None = None,
        servers: dict[str, Any] | None = None,
        custom_tools: dict[str, Any] | None = None,
        model_id: str | None = None,
        fast: str = "",
    ):
        from cursor_sdk import AgentOptions

        del mode
        options = AgentOptions(
            model=self._model_selection(model_id, fast=fast),
            api_key=self.config.cursor_api_key,
            name=name,
            local=self._local_options(workspace, custom_tools),
            mcp_servers=servers,
            mode="agent",
            tools=list(READ_TOOLS) if tools is None else tools,
        )
        if options.cloud is not None:
            raise RuntimeError("拒绝创建 Cloud Agent：当前服务只允许本地私有模式")
        return options

    def _send_options(self, *, mode: str = "agent", model_id: str | None = None, fast: str = ""):
        from cursor_sdk import SendOptions

        return SendOptions(model=self._model_selection(model_id, fast=fast), mode=mode)

    def is_running(self, chat_key: str) -> bool:
        with self._run_guard:
            return chat_key in self._runs

    def _arm_turn(self, chat_key: str) -> int:
        with self._run_guard:
            seq = self._turn_seq.get(chat_key, 0) + 1
            self._turn_seq[chat_key] = seq
            self._turn_open.add(chat_key)
            return seq

    def _wake_turn_wait(self, chat_key: str) -> None:
        slot = self._gate_slots.get((chat_key or "").strip())
        if not isinstance(slot, dict):
            return
        event = getattr(slot.get("gate"), "stop_event", None)
        if event is not None:
            event.set()

    def request_cancel(self, chat_key: str, *, wait: bool = True) -> bool:
        chat_key = (chat_key or "").strip()
        if not chat_key:
            return False
        with self._run_guard:
            if chat_key not in self._turn_open and chat_key not in self._runs:
                return False
            seq = self._turn_seq.get(chat_key, 0)
            run = self._runs.get(chat_key)
            if seq <= 0:
                return False
            self._cancel_seq[chat_key] = seq
        self._wake_turn_wait(chat_key)
        if run is None:
            self._emit(f"已记下停止，这一轮进入运行后会取消 chat={chat_key}")
            return True
        # 卡片回调必须马上返回。取消调用本身可能要等当前工具结束，放到后台，不能占着飞书那 3 秒。
        if not wait:
            threading.Thread(
                target=self._invoke_cancel,
                args=(chat_key, run),
                name="feishu_cancel",
                daemon=True,
            ).start()
            return True
        return self._invoke_cancel(chat_key, run)

    def _invoke_cancel(self, chat_key: str, run: Any) -> bool:
        try:
            if run.supports("cancel") and str(getattr(run, "status", "") or "") == "running":
                run.cancel()
                self._emit(f"已请求停止当前这一轮 chat={chat_key}")
                return True
        except Exception as exc:
            self._emit(f"停止当前这一轮失败 chat={chat_key}: {exc}")
        return False

    def _remember_agent(self, agent: Any, agent_id: str, tools: list[str] | None) -> None:
        agent_id = (agent_id or "").strip()
        if agent is None or not agent_id:
            return
        self._live_agents[agent_id] = agent
        self._live_tools[agent_id] = tuple(tools) if tools is not None else None
        self._live_used[agent_id] = time.monotonic()

    def _drop_live_agent(self, agent_id: str) -> Any:
        agent_id = (agent_id or "").strip()
        self._live_tools.pop(agent_id, None)
        self._live_used.pop(agent_id, None)
        return self._live_agents.pop(agent_id, None)

    def _maintenance_loop(self) -> None:
        while not self._maintenance_stop.wait(MAINTENANCE_INTERVAL_SEC):
            self._close_idle_agents()
            self._remember_processes()

    def _start_maintenance(self) -> None:
        if self._maintenance_thread is not None and self._maintenance_thread.is_alive():
            return
        self._maintenance_stop.clear()
        self._maintenance_thread = threading.Thread(target=self._maintenance_loop, name="cursor_maintenance", daemon=True)
        self._maintenance_thread.start()

    def _gate_slot(self, chat_key: str) -> dict[str, Any]:
        slot = self._gate_slots.get(chat_key)
        if slot is None:
            slot = {"gate": None}
            if chat_key:
                self._gate_slots[chat_key] = slot
        return slot

    def _close_live_agents(self) -> None:
        live = list(self._live_agents.items())
        self._live_agents.clear()
        self._live_tools.clear()
        self._live_used.clear()
        for agent_id, agent in live:
            try:
                agent.close()
            except Exception as exc:
                self._emit(f"关闭对话 Agent 失败 agent_id={agent_id}: {exc}")

    def _close_idle_agents(self) -> None:
        now = time.monotonic()
        dropped: list[tuple[str, Any]] = []
        with self._run_guard:
            if self._turn_open:
                return
            busy = {str(getattr(run, "agent_id", "") or "") for run in self._runs.values()}
            for agent_id, used in list(self._live_used.items()):
                if agent_id in busy or now - used < AGENT_IDLE_CLOSE_SEC:
                    continue
                agent = self._drop_live_agent(agent_id)
                if agent is not None:
                    dropped.append((agent_id, agent))
        for agent_id, agent in dropped:
            try:
                agent.close()
                self._emit(f"对话空闲超过 {AGENT_IDLE_CLOSE_SEC // 60} 分钟，已关闭句柄 agent_id={agent_id}")
            except Exception as exc:
                self._emit(f"关闭空闲对话句柄失败 agent_id={agent_id}: {exc}")

    def _close_client(self, client: Any, pids: set[int]) -> list[int]:
        """先记下 bridge 整棵进程树再关闭，关不掉的按记录结束。"""
        if pids:
            try:
                remember_tree(pids)
            except Exception as exc:
                self._emit(f"记录 bridge 进程失败: {exc}")
        try:
            client.close()
        except Exception as exc:
            self._emit(f"关闭 Cursor bridge 失败: {exc}")
        return sweep_recorded()

    def start(self) -> None:
        from cursor_sdk import CursorClient

        with self._lock:
            if self._client is not None:
                return
            if self._stopping:
                raise RuntimeError("启动已取消")
            workspace = self.config.workspace
            if not workspace.is_dir():
                raise RuntimeError(f"工作区不存在: {workspace}")
            _patch_windows_bridge_discovery()
            BRIDGE_STATE_DIR.mkdir(parents=True, exist_ok=True)
            leftover = sweep_recorded() + sweep_orphan_bridges() + sweep_orphan_mcp()
            if leftover:
                self._emit(f"已清理上次残留的 bridge / MCP 进程: {sorted(set(leftover))}")
            self._bridge_pids.clear()
            self._emit(f"正在启动 Cursor 本地 bridge，工作区={workspace}")
            client = CursorClient.launch_bridge(
                workspace=str(workspace),
                state_root=str(BRIDGE_STATE_DIR),
                timeout=float(self.config.bridge_timeout_sec),
                local=self._local_options(workspace),
                allow_api_key_env_fallback=False,
            )
            _wait_out_slow_model(client)
            pids = bridge_pids_from_client(client)
            if self._stopping:
                killed = self._close_client(client, pids)
                if killed:
                    self._emit(f"启动被取消，已结束进程: {killed}")
                raise RuntimeError("启动已取消")
            self._bridge_pids.update(pids)
            self._remember_processes()
            self._client = client
            self._start_maintenance()
            if pids:
                self._emit(f"Cursor 本地 bridge 已就绪 pid={sorted(pids)}")
            else:
                self._emit("Cursor 本地 bridge 已就绪")

    def _recover_bridge(self, reason: str, *, own_chat: str = "") -> bool:
        """本地 bridge 卡死时换一个新的。还有别的对话在跑就不动，返回 False。

        卡死的 bridge 上每个请求都要等满超时才失败，之后所有对话都用不了，只能整个换掉。
        旧句柄不逐个关：关闭请求同样发给卡死的进程，每个都要再等一次超时。直接按进程记录结束。
        """
        with self._recover_lock:
            with self._run_guard:
                others = (set(self._runs) | set(self._turn_open)) - {own_chat}
            if others or self._stopping:
                self._emit(f"Cursor 本地 bridge 没有应答（{reason}），还有对话在跑，暂不重启: {sorted(others)}")
                return False
            self._emit(f"Cursor 本地 bridge 没有应答（{reason}），正在重启它")
            self._live_agents.clear()
            self._live_tools.clear()
            self._live_used.clear()
            with self._lock:
                client = self._client
                self._client = None
                pids = set(self._bridge_pids)
                self._bridge_pids.clear()
            if client is not None:
                try:
                    pids.update(bridge_pids_from_client(client))
                except Exception:
                    pass
            # 先按进程结束，再关客户端。反过来的话，关闭请求会先在卡死的进程上等满一次超时。
            killed: list[int] = []
            for pid in sorted(pids):
                try:
                    killed += kill_tree(pid)
                except Exception as exc:
                    self._emit(f"结束卡死的 bridge 进程失败 pid={pid}: {exc}")
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            killed += sweep_recorded()
            killed += sweep_orphan_mcp()
            if killed:
                self._emit(f"已结束卡死的 bridge / MCP 进程: {sorted(set(killed))}")
            try:
                self.start()
            except Exception as exc:
                self._emit(f"重启 Cursor 本地 bridge 失败: {exc}")
                return False
            return True

    def request_stop(self) -> None:
        self._stopping = True

    def stop(self) -> None:
        self.request_stop()
        self._maintenance_stop.set()
        self._close_live_agents()
        try:
            with self._lock:
                client = self._client
                self._client = None
                pids = set(self._bridge_pids)
                self._bridge_pids.clear()
            if client is not None:
                pids.update(bridge_pids_from_client(client))
                killed = self._close_client(client, pids)
            else:
                killed = sweep_recorded()
            killed += sweep_orphan_mcp()
            try:
                from cursor_sdk import close_default_client

                close_default_client()
            except Exception:
                pass
            if killed:
                self._emit(f"已结束 bridge / MCP 进程: {killed}")
            self._emit("Cursor 本地 bridge / MCP 已停止")
        finally:
            self._stopping = False

    def _require_client(self):
        client = self._client
        if client is None:
            raise RuntimeError("Cursor bridge 尚未启动")
        return client

    def _reject_cloud(self, agent_id: str | None) -> None:
        if agent_id and str(agent_id).startswith("bc-"):
            raise RuntimeError(f"拒绝使用云端 Agent ({agent_id})，当前服务只允许本地对话")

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
        fast: str = "",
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
        one_shot: bool = False,
        resume_only: bool = False,
        read_only_mcp: bool = False,
        read_only: bool = False,
        caps: Collection[str] | None = None,
    ) -> dict[str, Any]:
        """catalog_hint 为假时新建对话也不附飞书侧 CATALOG；tool_names 给出时只注册这几个自定义工具。"""
        from cursor_sdk import CursorAgentError, SDKImage, StdioMcpServerConfig, UserMessage

        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("prompt 不能为空")
        mode = "agent"
        workspace = Path(workspace or self.config.workspace)
        missing_images = [str(path) for path in image_paths or [] if not Path(path).is_file()]
        if missing_images:
            raise FileNotFoundError("视觉输入文件不存在：" + "；".join(missing_images))
        images = [SDKImage.from_file(Path(path)) for path in image_paths or []]

        client = self._require_client()
        resolved = (agent_id or "").strip() or None
        chat_key = (chat_key or "").strip()
        turn_seq = self._arm_turn(chat_key) if chat_key else 0
        slot = self._gate_slot(chat_key)
        slot.update(
            gate=gate,
            bind_workspace=on_bind_workspace,
            bind_group_default=on_bind_group_default,
            set_reply_mode=on_set_reply_mode,
            open_topic=on_open_topic,
            read_group_history=on_read_group_history,
            download_history_media=on_download_history_media,
            chat_name=on_chat_name,
            bind_chat_agent=on_bind_chat_agent,
            register_user=on_register_user,
            chat_members=on_chat_members,
            chat_memory_get=on_get_chat_memory,
            chat_memory_set=on_set_chat_memory,
        )
        requested = resolved
        try:
            custom_tools = _interaction_tools(slot, tool_names)
            can_edit = not read_only and "edit_other_files" in (caps or ())
            builtin_tools = [*READ_TOOLS, "edit"] if can_edit else list(READ_TOOLS)
            specs = workspace_mcp_specs(
                workspace, enabled=self.config.workspace_mcp, caps=caps, restricted=read_only or read_only_mcp
            )
            servers = {key: StdioMcpServerConfig(**spec) for key, spec in specs.items()}
            for attempt in (1, 2):
                agent = None
                created = requested is None
                partial = ""
                handed = False
                watchdog_stop: threading.Event | None = None
                try:
                    chat_label = chat_key or "-"
                    open_kind = "新建" if requested is None else "续接"
                    open_started = time.monotonic()
                    self._runtime_log(f"打开对话 开始 chat={chat_label} 方式={open_kind}")
                    try:
                        agent, resolved, created = self._open_agent(
                            client,
                            workspace,
                            name=name,
                            agent_id=requested,
                            created=requested is None,
                            mode=mode,
                            tools=builtin_tools,
                            servers=servers,
                            custom_tools=custom_tools,
                            model_id=model_id,
                            fast=fast,
                            reuse_cache=attempt == 1 and not resume_only and not self.config.workspace_mcp,
                            resume_only=resume_only,
                        )
                    except Exception as exc:
                        self._runtime_log(
                            f"打开对话 失败 chat={chat_label} 方式={open_kind} "
                            f"用时_ms={int((time.monotonic() - open_started) * 1000)} 错误={exc}"
                        )
                        raise
                    self._runtime_log(
                        f"打开对话 结束 chat={chat_label} agent_id={resolved} "
                        f"新建={int(bool(created))} "
                        f"用时_ms={int((time.monotonic() - open_started) * 1000)}"
                    )
                    prefix = (preamble or "").strip()
                    if catalog_hint and created:
                        prefix = CATALOG_HINT + prefix
                    full_prompt = f"{prefix}\n\n{prompt}" if prefix else prompt
                    message: Any = UserMessage(text=full_prompt, images=images) if images else full_prompt
                    send_started = time.monotonic()
                    self._runtime_log(f"发送 开始 chat={chat_label} agent_id={resolved}")
                    try:
                        options = self._send_options(mode=mode, model_id=model_id, fast=fast)
                        run = agent.send(message, options)
                    except Exception as exc:
                        self._runtime_log(
                            f"发送 失败 chat={chat_label} agent_id={resolved} "
                            f"用时_ms={int((time.monotonic() - send_started) * 1000)} 错误={exc}"
                        )
                        raise
                    handed = True
                    self._runtime_log(
                        f"发送 已交给本地 chat={chat_label} agent_id={resolved} "
                        f"用时_ms={int((time.monotonic() - send_started) * 1000)}"
                    )
                    if chat_key:
                        with self._run_guard:
                            self._runs[chat_key] = run
                            marked = self._cancel_seq.get(chat_key) == turn_seq
                        if marked and run.supports("cancel"):
                            self._wake_turn_wait(chat_key)
                            run.cancel()
                    activity = {"at": time.monotonic(), "timed_out": "", "send_at": send_started}
                    watchdog_stop = threading.Event()
                    threading.Thread(
                        target=self._watch_run,
                        args=(run, chat_key, activity, watchdog_stop),
                        name=f"watchdog_{chat_key[-6:]}",
                        daemon=True,
                    ).start()
                    try:
                        partial, usage = self._consume_run(run, chat_key, on_progress, activity)
                        result = run.wait()
                    finally:
                        watchdog_stop.set()
                    status = str(getattr(result, "status", "") or "").lower()
                    final_id = getattr(result, "agent_id", None) or resolved
                    self._reject_cloud(final_id)
                    text, saw_output = select_formal_reply(
                        streamed=partial,
                        sdk_result=str(getattr(result, "result", None) or ""),
                    )
                    if usage is None:
                        usage = getattr(result, "usage", None)
                    ok = status in {"finished", "success"}
                    payload = {
                        "ok": ok,
                        "created": created,
                        "agent_id": final_id,
                        "run_id": getattr(result, "id", "") or "",
                        "status": status or "unknown",
                        "result": text,
                        "saw_output": saw_output,
                        "duration_ms": getattr(result, "duration_ms", 0) or 0,
                        "workspace": str(workspace),
                        "usage_text": _format_usage(usage),
                        "mode": mode,
                        # 看门狗判定的同一刻正常结束时，cancel 不会生效，不能把正常结果说成超时停止。
                        "timed_out": activity["timed_out"] if status == "cancelled" else "",
                    }
                    self._emit(
                        f"Cursor 运行完成 agent_id={final_id} status={payload['status']} "
                        f"duration_ms={payload['duration_ms']}"
                    )
                    return payload
                except CursorAgentError as exc:
                    # 内存句柄失效时续一次。仅续接的任务交付后可能已经写文件，不能重发。
                    if (
                        attempt == 1
                        and not (resume_only and handed)
                        and requested
                        and not created
                        and not partial
                        and _is_unknown_agent(exc)
                    ):
                        stale_id = str(getattr(agent, "agent_id", "") or resolved or requested)
                        self._emit(f"当前 bridge 不认这个对话，丢掉句柄后重新接上 agent_id={stale_id}")
                        self._drop_live_agent(stale_id)
                        if agent is not None:
                            try:
                                agent.close()
                            except Exception as close_exc:
                                self._emit(f"关闭失效对话句柄失败 agent_id={stale_id}: {close_exc}")
                        if chat_key:
                            with self._run_guard:
                                self._runs.pop(chat_key, None)
                        resolved = requested
                        continue
                    # 还没交给模型就超时：bridge 卡死了。换一个新的 bridge 再试一次，旧对话按对话号续上。
                    if attempt == 1 and not handed and _is_bridge_timeout(exc):
                        if chat_key:
                            with self._run_guard:
                                self._runs.pop(chat_key, None)
                        if self._recover_bridge("打开对话超时", own_chat=chat_key):
                            client = self._require_client()
                            resolved = requested
                            continue
                    retryable = getattr(exc, "is_retryable", None)
                    raise RuntimeError(f"Cursor 运行失败: {exc} retryable={retryable}") from exc
        finally:
            if chat_key:
                with self._run_guard:
                    self._runs.pop(chat_key, None)
                    self._turn_open.discard(chat_key)
                    if self._cancel_seq.get(chat_key) == turn_seq:
                        self._cancel_seq.pop(chat_key, None)
                    if one_shot:
                        self._gate_slots.pop(chat_key, None)
                        self._turn_seq.pop(chat_key, None)
            if resume_only and resolved:
                # 仅续接这一轮的临时句柄不能带到下一轮。
                temporary = self._drop_live_agent(resolved)
                if temporary is not None:
                    try:
                        temporary.close()
                    except Exception as exc:
                        self._emit(f"关闭临时续聊句柄失败：{exc}")
            if resolved and resolved in self._live_agents:
                self._live_used[resolved] = time.monotonic()
            if not self._stopping and self._client is not None:
                self._remember_processes()

    def _open_agent(
        self,
        client: Any,
        workspace: Path,
        *,
        name: str | None,
        agent_id: str | None,
        created: bool,
        mode: str,
        tools: list[str] | None,
        servers: dict[str, Any],
        custom_tools: dict[str, Any] | None,
        model_id: str | None,
        fast: str = "",
        reuse_cache: bool = True,
        resume_only: bool = False,
    ):
        from cursor_sdk import Agent

        def options() -> Any:
            return self._agent_options(
                workspace,
                name=name,
                mode=mode,
                tools=tools,
                servers=servers,
                custom_tools=custom_tools,
                model_id=model_id,
                fast=fast,
            )

        if resume_only and (created or not agent_id):
            raise ValueError("缺少可继续的原对话")
        wanted = tuple(tools) if tools is not None else None
        if agent_id and not created:
            cached = self._live_agents.get(agent_id)
            if reuse_cache and cached is not None and self._live_tools.get(agent_id) == wanted:
                self._emit(f"继续 Cursor 对话 agent_id={agent_id}，复用已有 MCP")
                return cached, agent_id, False
            if cached is not None:
                self._drop_live_agent(agent_id)
                try:
                    cached.close()
                except Exception as exc:
                    self._emit(f"关闭旧 Agent 句柄失败 agent_id={agent_id}: {exc}")
            self._reject_cloud(agent_id)
            try:
                opened = Agent.resume(agent_id, options(), client=client)
            except Exception as exc:
                if resume_only:
                    raise
                self._emit(f"resume 失败，改为新建对话: {exc}")
            else:
                self._reject_cloud(opened.agent_id)
                self._emit(f"继续 Cursor 对话 agent_id={opened.agent_id}")
                self._remember_agent(opened, opened.agent_id, tools)
                return opened, opened.agent_id, False
        opened = Agent.create(options(), client=client)
        self._reject_cloud(opened.agent_id)
        self._emit(f"新建 Cursor 对话 agent_id={opened.agent_id}")
        self._remember_agent(opened, opened.agent_id, tools)
        return opened, opened.agent_id, True

    def _watch_run(self, run: Any, chat_key: str, activity: dict[str, Any], stop: threading.Event) -> None:
        started = time.monotonic()
        while not stop.wait(WATCHDOG_TICK_SEC):
            now = time.monotonic()
            if now - activity["at"] >= TURN_IDLE_LIMIT_SEC:
                reason = f"超过 {TURN_IDLE_LIMIT_SEC // 60} 分钟没有任何进展"
            elif now - started >= TURN_MAX_SEC:
                reason = f"这一轮已经跑了 {TURN_MAX_SEC // 3600} 小时"
            else:
                continue
            activity["timed_out"] = reason
            self._emit(f"{reason}，自动停止 chat={chat_key}")
            try:
                if run.supports("cancel"):
                    run.cancel()
            except Exception as exc:
                if "terminal status" not in str(exc):
                    self._emit(f"看门狗停止失败 chat={chat_key}: {exc}")
            return

    def _consume_run(
        self,
        run: Any,
        chat_key: str,
        on_progress: Callable[[str], None] | None,
        activity: dict[str, Any] | None = None,
    ):
        assembler = ReplyAssembler()
        usage = None
        tool_line = ""
        phase = "thinking"
        last_summary = ""
        last_emit = 0.0
        step = ""
        try:
            for message in run.messages():
                if activity is not None:
                    activity["at"] = time.monotonic()
                    if not activity.get("noted"):
                        activity["noted"] = True
                        kind = str(getattr(message, "type", "") or "") or "-"
                        sent = activity.get("send_at")
                        waited = ""
                        if isinstance(sent, float):
                            waited = f" 距发送_ms={int((time.monotonic() - sent) * 1000)}"
                        self._runtime_log(
                            f"模型第一条事件 chat={chat_key or '-'} 类型={kind}{waited}"
                        )
                if chat_key and self._should_cancel(chat_key, run):
                    break
                kind = str(getattr(message, "type", "") or "")
                if kind == "thinking":
                    phase = "thinking"
                elif kind == "assistant":
                    chunk = _assistant_text(message)
                    if chunk:
                        assembler.assistant(chunk)
                    if phase != "tool":
                        phase = "writing"
                elif kind == "tool_call":
                    status = str(getattr(message, "status", "") or "")
                    if status != "completed":
                        tool_line = _tool_line(message)
                        phase = "tool"
                    elif phase == "tool":
                        phase = "writing"
                elif kind == "usage":
                    usage = getattr(message, "usage", None) or usage
                elif kind == "task":
                    tool_line = "子任务"
                    phase = "tool"
                if kind == "tool_call" and str(getattr(message, "status", "") or "") != "completed":
                    found = step_goal(assembler.current)
                    if found:
                        step = found
                    else:
                        found = _tool_step(message)
                        if found:
                            step = found
                    assembler.end_segment()
                summary = _progress_line(phase, tool_line)
                if step and phase == "tool" and tool_line_is_bare(tool_line):
                    summary = step
                now = time.monotonic()
                if (
                    on_progress
                    and summary
                    and summary != last_summary
                    and now - last_emit >= PROGRESS_INTERVAL_SEC
                ):
                    last_emit = now
                    last_summary = summary
                    try:
                        on_progress(summary)
                    except Exception as exc:
                        self._emit(f"回写进度失败: {exc}")
        except Exception as exc:
            self._emit(f"读取 Cursor 流失败，改为等待结束: {exc}")
        return assembler.reply(), usage

    def _should_cancel(self, chat_key: str, run: Any) -> bool:
        with self._run_guard:
            marked = bool(chat_key) and self._cancel_seq.get(chat_key) == self._turn_seq.get(chat_key)
        if not marked:
            return False
        try:
            if run.supports("cancel"):
                run.cancel()
        except Exception as exc:
            if "terminal status" not in str(exc):
                self._emit(f"停止流式运行失败: {exc}")
        return True

    def list_model_lines(self) -> list[str]:
        lines = []
        for item in self._list_models():
            label = getattr(item, "display_name", "") or getattr(item, "id", "")
            model_id = getattr(item, "id", "")
            if model_id:
                lines.append(f"{model_id}  {label}".strip())
        return lines

    def _resume_for_read(self, agent_id: str, workspace: Path | None) -> tuple[Any, bool]:
        """取一个对话句柄做重载、读用量或读原文。缓存里没有时临时续上，用完要关。"""
        from cursor_sdk import Agent

        agent = self._live_agents.get(agent_id)
        if agent is not None:
            return agent, False
        client = self._require_client()
        options = self._agent_options(Path(workspace or self.config.workspace))
        return Agent.resume(agent_id, options, client=client), True

    def _release_read(self, agent: Any, temporary: bool) -> None:
        if temporary and agent is not None:
            try:
                agent.close()
            except Exception:
                pass
        if not self._stopping and self._client is not None:
            self._remember_processes()

    def reload_agent(self, agent_id: str, workspace: Path | None = None) -> None:
        agent_id = (agent_id or "").strip()
        if not agent_id:
            raise ValueError("还没有 Cursor 对话，先发一条消息")
        self._reject_cloud(agent_id)
        agent, temporary = self._resume_for_read(agent_id, workspace)
        try:
            agent.reload()
            self._emit(f"已重载规则与 MCP agent_id={agent_id}")
        finally:
            self._release_read(agent, temporary)

    def usage_text(self, agent_id: str, workspace: Path | None = None) -> str:
        agent_id = (agent_id or "").strip()
        if not agent_id:
            return "这个对话还没有用量。"
        self._reject_cloud(agent_id)
        agent, temporary = self._resume_for_read(agent_id, workspace)
        try:
            usage = agent.get_usage()
        finally:
            self._release_read(agent, temporary)
        total = getattr(usage, "usage", None)
        text = _format_usage(total)
        cost = getattr(usage, "cost", None)
        if cost is not None:
            charged = getattr(cost, "charged_cents", None)
            if charged:
                text += f"，记账 {charged:.2f} 美分"
        return text or "还没有读到用量。"

    def list_transcript(self, agent_id: str, workspace: Path | None = None) -> list[dict[str, Any]]:
        agent_id = (agent_id or "").strip()
        if not agent_id:
            raise ValueError("agent_id 不能为空")
        self._reject_cloud(agent_id)
        with self._run_guard:
            busy = any(str(getattr(run, "agent_id", "") or "") == agent_id for run in self._runs.values())
        if busy:
            raise RuntimeError("这一轮还在跑，结束后再拉 Cursor 原文。")
        agent, temporary = self._resume_for_read(agent_id, workspace)
        try:
            items = []
            for message in agent.list_messages():
                texts: list[str] = []
                _collect_texts(getattr(message, "message", None), texts)
                unique: list[str] = []
                seen: set[str] = set()
                for part in texts:
                    if part not in seen:
                        seen.add(part)
                        unique.append(part)
                items.append(
                    {
                        "role": str(getattr(message, "type", "") or "unknown"),
                        "text": "\n---\n".join(unique),
                        "uuid": str(getattr(message, "uuid", "") or ""),
                    }
                )
            return items
        finally:
            self._release_read(agent, temporary)

    def delete(self, agent_id: str) -> str:
        from cursor_sdk import Agent, AgentNotFoundError

        agent_id = (agent_id or "").strip()
        if not agent_id:
            raise ValueError("agent_id 不能为空")
        self._reject_cloud(agent_id)
        client = self._require_client()
        live = self._drop_live_agent(agent_id)
        if live is not None:
            try:
                live.close()
            except Exception as exc:
                self._emit(f"关闭对话 Agent 失败 agent_id={agent_id}: {exc}")
                # 关闭都超时说明 bridge 卡死了。接着发删除、归档只会各再等一次超时，先把 bridge 换掉。
                if _is_bridge_timeout(exc) and self._recover_bridge("关闭对话超时"):
                    client = self._require_client()
        try:
            Agent.delete(agent_id, client=client)
            self._emit(f"已删除 Cursor 对话 agent_id={agent_id}")
            return "deleted"
        except AgentNotFoundError:
            return "not_found"
        except Exception as exc:
            if "not found" in str(exc).lower():
                return "not_found"
            try:
                Agent.archive(agent_id, client=client)
                self._emit(f"删除失败，已归档 Cursor 对话 agent_id={agent_id}: {exc}")
                return "archived"
            except AgentNotFoundError:
                return "not_found"
            except Exception as archive_exc:
                if "not found" in str(archive_exc).lower():
                    return "not_found"
                raise RuntimeError(
                    f"关闭 Cursor 对话失败 agent_id={agent_id}: {exc}; archive={archive_exc}"
                ) from archive_exc
