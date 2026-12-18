"""外部与跨 Agent 协作按轮选择文件权限，支持 Cursor / Codex / Antigravity 与连续续聊。"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from bridge.agent_cleanup import drain
from bridge.config import (
    BACKEND_LABELS,
    BACKENDS,
    AppConfig,
    backend_of_agent,
    proxy_secret_values,
    resolve_workspace_target,
    workspace_label,
    workspace_switch_request,
)
from bridge.external import (
    ANTIGRAVITY_EFFORTS,
    DEFAULT_EXTERNAL_LABEL,
    EFFORT_BACKENDS,
    validate_mode,
)
from bridge.paths import SECRETS_PATH
from bridge.prompts import TurnFacts, turn_context
from bridge.router import RuntimeRouter
from bridge.store import SessionStore

EXTERNAL_PREFIX = "ext_"
CHAT_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
# 自定义工具里提问、计划确认、发图、群历史这些都要飞书对话才能用，这里只注册换目录。
EXTERNAL_TOOL_NAMES = ("bind_workspace",)
REDACTED = "***"

LogFn = Callable[[str], None]


@dataclass(frozen=True)
class ExternalTurnResult:
    text: str
    backend: str
    label: str
    model: str = ""
    effort: str = ""
    workspace: str = ""
    ok: bool = True
    status: str = "finished"
    mode: str = "readonly"


class ExternalBusy(RuntimeError):
    pass


class ExternalInvalid(RuntimeError):
    pass


class ExternalConflict(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ExternalNotReady(RuntimeError):
    pass


def _canonical_path(raw: str | Path) -> Path:
    path = Path(raw)
    try:
        return path.resolve()
    except OSError:
        return path


class ExternalTurns:
    def __init__(
        self,
        config: AppConfig,
        store: SessionStore,
        runtime: RuntimeRouter,
        log: LogFn | None = None,
        on_sessions_changed: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runtime = runtime
        self._log = log or (lambda _msg: None)
        self._on_sessions_changed = on_sessions_changed or (lambda: None)
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[threading.Lock, int]] = {}

    @staticmethod
    def conv_id(chat_id: str) -> str:
        return EXTERNAL_PREFIX + chat_id

    def run(
        self,
        chat_id: str,
        prompt: str,
        *,
        backend: str | None = None,
        mode: str = "readonly",
        label: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        workspace: Path | None = None,
        stop_event: threading.Event | None = None,
        on_acquired: Callable[[], None] | None = None,
        on_before_release: Callable[[], None] | None = None,
    ) -> ExternalTurnResult:
        """跑完这一轮返回结果、实际后端、标签与模型信息。同一个 chat_id 正在跑时抛 ExternalBusy。"""
        mode = validate_mode(mode)
        # 只读轮次可能已换过工作区，不能把上一次绑定当作本轮的写入授权。
        if mode == "editable" and workspace is None:
            raise ExternalInvalid("可修改模式每轮都必须显式指定 workspace")
        conv = self.conv_id(chat_id)
        with self._guard:
            lock, refs = self._locks.get(conv, (threading.Lock(), 0))
            self._locks[conv] = (lock, refs + 1)
        acquired = lock.acquire(blocking=False)
        if not acquired:
            self._release_lock_entry(conv)
            raise ExternalBusy(f"chat_id={chat_id} 上一轮还没结束")
        try:
            if on_acquired is not None:
                on_acquired()
            with self.store.turn_scope(conv):
                return self._run(
                    conv,
                    chat_id,
                    prompt,
                    backend=backend,
                    mode=mode,
                    label=label,
                    model=model,
                    effort=effort,
                    requested_workspace=workspace,
                    stop_event=stop_event,
                )
        finally:
            if on_before_release is not None:
                try:
                    on_before_release()
                except Exception:
                    pass
            lock.release()
            self._release_lock_entry(conv)

    def _release_lock_entry(self, conv: str) -> None:
        with self._guard:
            entry = self._locks.get(conv)
            if entry is None:
                return
            lock, refs = entry
            if refs <= 1:
                self._locks.pop(conv, None)
            else:
                self._locks[conv] = (lock, refs - 1)

    def redact(self, text: str) -> str:
        for value in self._secret_values():
            text = text.replace(value, REDACTED)
        return text

    def _secret_values(self) -> list[str]:
        values = [
            self.config.cursor_api_key,
            self.config.app_secret,
            *proxy_secret_values(self.config.antigravity_proxy),
        ]
        try:
            secrets = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
            values.extend(str(value) for value in secrets.values() if isinstance(value, str))
        except (OSError, ValueError, AttributeError):
            pass
        # 太短的值替换会误伤正文，密钥都远长于这个长度。
        return sorted({value.strip() for value in values if len(value.strip()) >= 8}, key=len, reverse=True)

    def _notify(self) -> None:
        try:
            self._on_sessions_changed()
        except Exception:
            pass

    def _run(
        self,
        conv: str,
        chat_id: str,
        prompt: str,
        *,
        mode: str,
        backend: str | None = None,
        label: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        requested_workspace: Path | None = None,
        stop_event: threading.Event | None = None,
    ) -> ExternalTurnResult:
        session = self.store.get(conv)
        bound = str((session or {}).get("workspace") or "").strip()
        agent_id = str((session or {}).get("agent_id") or "").strip() or None
        if agent_id and self.store.is_forgotten(agent_id):
            agent_id = None
        if session is not None:
            if agent_id:
                bound_backend = backend_of_agent(agent_id)
            elif session.get("backend") in BACKENDS:
                bound_backend = str(session["backend"])
            else:
                bound_backend = "cursor"
            if backend is not None and backend != bound_backend:
                raise ExternalConflict(
                    "backend_mismatch",
                    f"chat_id={chat_id} 已绑定 {BACKEND_LABELS[bound_backend]}，"
                    f"不能切换到 {BACKEND_LABELS[backend]}，请更换 chat_id",
                )
            actual_backend = bound_backend
        else:
            actual_backend = backend or self.config.default_backend
        if actual_backend not in EFFORT_BACKENDS and effort is not None:
            raise ExternalInvalid("Cursor 后端不支持 effort，只有 Codex 和 Antigravity 支持思考强度")
        if actual_backend == "antigravity" and effort is not None and effort not in ANTIGRAVITY_EFFORTS:
            raise ExternalInvalid("Antigravity 后端的 effort 须为 low、medium、high、xhigh 或 max")

        if bound:
            bound_canonical = _canonical_path(bound)
            if requested_workspace is not None and _canonical_path(requested_workspace) != bound_canonical:
                raise ExternalConflict(
                    "workspace_mismatch",
                    f"chat_id={chat_id} 已绑定工作区 {bound_canonical}，不能直接改为 {_canonical_path(requested_workspace)}，"
                    "请更换 chat_id 或在对话中切换工作区",
                )
            if not bound_canonical.is_dir():
                raise ExternalInvalid(
                    f"chat_id={chat_id} 绑定的工作区目录不存在：{bound_canonical}，请恢复目录或更换 chat_id"
                )
            workspace = bound_canonical
        elif requested_workspace is not None:
            workspace = _canonical_path(requested_workspace)
        else:
            workspace = _canonical_path(self.config.workspace)

        stored_label = str((session or {}).get("external_label") or "").strip()
        actual_label = label or stored_label or DEFAULT_EXTERNAL_LABEL
        has_saved_model = session is not None and session.get("external_model") is not None
        has_saved_effort = session is not None and session.get("external_effort") is not None
        stored_model = str((session or {}).get("external_model") or "").strip()
        stored_effort = str((session or {}).get("external_effort") or "").strip()
        if actual_backend == "codex":
            actual_model = model or stored_model or self.config.codex_model
            actual_effort = effort or stored_effort or self.config.codex_effort
            commit_model: str | None = actual_model
            commit_effort: str | None = actual_effort
        elif actual_backend == "antigravity":
            actual_model = model or (stored_model if has_saved_model else self.config.antigravity_model)
            actual_effort = effort or (stored_effort if has_saved_effort else self.config.antigravity_effort)
            commit_model = actual_model
            commit_effort = actual_effort
        else:
            actual_model = model or stored_model or self.config.model_id
            actual_effort = ""
            commit_model = (model or stored_model) or None
            commit_effort = None

        if not self.runtime.backend_ready(actual_backend):
            if actual_backend == "codex":
                reason = "未找到 codex 命令行，Codex 后端不可用"
            elif actual_backend == "antigravity":
                reason = "未找到 agy 命令行，Antigravity 后端不可用"
            else:
                reason = "桥没有在监听"
            raise ExternalNotReady(reason)
        if stop_event is not None and stop_event.is_set():
            return ExternalTurnResult(
                text="",
                mode=mode,
                backend=actual_backend,
                label=actual_label,
                model=actual_model,
                effort=actual_effort,
                workspace=str(workspace),
                ok=False,
                status="cancelled",
            )

        # 不在运行前覆盖已保存的 external_model / external_effort：若本轮模型名被后端拒绝，保留上一组可用配置。
        self.store.upsert(
            conv,
            chat_type="external",
            backend=actual_backend,
            external_label=actual_label,
            workspace=str(workspace),
            status="running",
            last_prompt=prompt[:200],
        )
        self.store.append_turn(conv, "user", prompt, external_mode=mode)
        self._notify()
        effort_note = f" effort={actual_effort}" if actual_effort else ""
        self._log(
            f"外部检查开始 chat_id={chat_id} [{actual_label}] backend={actual_backend} mode={mode} "
            f"model={actual_model or '默认'}{effort_note} 工作区={workspace} {'续聊' if agent_id else '新对话'}"
        )
        started = time.monotonic()
        try:
            result, workspace, switched = self._send_with_switch(
                conv,
                chat_id,
                prompt,
                workspace,
                agent_id,
                actual_backend,
                actual_label,
                actual_model,
                actual_effort,
                stop_event,
                mode=mode,
            )
        except Exception as exc:
            message = self.redact(str(exc))
            self.store.upsert(conv, status="error", last_result=f"处理失败: {message}"[:500])
            self.store.append_turn(conv, "assistant", f"处理失败: {message}", backend=actual_backend)
            self._notify()
            self._log(f"外部检查失败 chat_id={chat_id} [{actual_label}] backend={actual_backend}: {message}")
            raise
        status = str(result.get("status") or "")
        turn_ok = bool(result.get("ok"))
        text = str(result.get("result") or f"{BACKEND_LABELS[actual_backend]} 没有返回文本。")
        timed_out = str(result.get("timed_out") or "")
        if timed_out:
            text = text.rstrip() + f"\n\n{timed_out}，已自动停止这一轮。"
        elif status == "cancelled":
            text = text.rstrip() + "\n\n这一轮已停止。"
        if agent_id and result.get("created") and not switched:
            text = text.rstrip() + "\n\n（之前的对话没能接上，这一轮按新对话处理，之前的上下文没有带上。）"
        text = self.redact(text)
        with self.store.atomic():
            current = self.store.get(conv) or {}
            current_ws = str(current.get("workspace") or "").strip()
            ws_changed = bool(current_ws) and _canonical_path(current_ws) != _canonical_path(workspace)
            if self.store.is_stale(conv) or (
                not switched and (self.store.bound_agent(conv) != (agent_id or "") or ws_changed)
            ):
                self.store.retire_unbound_agent(result.get("agent_id"), conv)
                raise_after_commit = True
            else:
                raise_after_commit = False
                upsert_extra: dict[str, Any] = {}
                if turn_ok or (
                    actual_backend == "antigravity"
                    and bool(result.get("agent_id"))
                    and result.get("config_applied") is True
                ):
                    upsert_extra["external_model"] = commit_model
                    upsert_extra["external_effort"] = commit_effort
                self.store.upsert(
                    conv,
                    chat_type="external",
                    backend=actual_backend,
                    external_label=actual_label,
                    agent_id=result.get("agent_id") or None,
                    workspace=str(workspace),
                    status="idle" if turn_ok or status == "cancelled" else "error",
                    last_prompt=prompt[:200],
                    last_result=text[:500],
                    **upsert_extra,
                )
                self.store.append_turn(conv, "assistant", text, backend=actual_backend)
        if raise_after_commit:
            raise RuntimeError("此代对话已关闭或已更换 Agent")
        self._notify()
        self._log(
            f"外部检查完成 chat_id={chat_id} [{actual_label}] backend={actual_backend} mode={mode} "
            f"model={actual_model or '默认'}{effort_note} status={status or 'unknown'} "
            f"用时 {time.monotonic() - started:.0f}s 结论 {len(text)} 字"
        )
        return ExternalTurnResult(
            text=text,
            mode=mode,
            backend=actual_backend,
            label=actual_label,
            model=actual_model,
            effort=actual_effort,
            workspace=str(workspace),
            ok=turn_ok,
            status=status or ("finished" if turn_ok else "error"),
        )

    def _send_with_switch(
        self,
        conv: str,
        chat_id: str,
        prompt: str,
        workspace: Path,
        agent_id: str | None,
        backend: str,
        label: str,
        model: str,
        effort: str,
        stop_event: threading.Event | None,
        *,
        mode: str,
    ) -> tuple[dict[str, Any], Path, bool]:
        pending: dict[str, Path] = {}
        result = self._send(
            conv,
            chat_id,
            prompt,
            workspace,
            agent_id,
            pending,
            backend=backend,
            mode=mode,
            label=label,
            model=model,
            effort=effort,
            stop_event=stop_event,
        )
        if self.store.is_stale(conv):
            self.store.retire_unbound_agent(result.get("agent_id"), conv)
            raise RuntimeError("此代对话已关闭")
        target = pending.get("workspace")
        if target is None:
            return result, workspace, False
        if stop_event is not None and stop_event.is_set():
            return dict(result, ok=False, status="cancelled"), workspace, False
        old = str(result.get("agent_id") or "").strip()
        if workspace_switch_request(prompt) is not None:
            if not self.store.rebind(conv, old, workspace=str(target)):
                raise RuntimeError("此代对话已关闭")
            drain(self.store, self.runtime, self._log)
            self._log(f"外部检查换目录 chat_id={chat_id} [{label}] backend={backend} {workspace} -> {target}")
            done = {"ok": True, "status": "finished", "result": f"已切换到{workspace_label(target)}：{target}。"}
            return done, target, True

        # 换目录并重跑问题：先在新目录执行第二次 send，待拿到有效结果或新 Agent 后再退役旧 Agent 并改绑。
        self._log(f"外部检查换目录重跑 chat_id={chat_id} [{label}] backend={backend} {workspace} -> {target}")
        try:
            second = self._send(
                conv,
                chat_id,
                prompt,
                target,
                None,
                {},
                backend=backend,
                mode=mode,
                label=label,
                model=model,
                effort=effort,
                stop_event=stop_event,
                allow_switch=False,
            )
        except Exception:
            if old and old != (agent_id or ""):
                self.store.retire_unbound_agent(old, conv)
            raise
        if self.store.is_stale(conv):
            self.store.retire_unbound_agent(second.get("agent_id"), conv)
            raise RuntimeError("此代对话已关闭")
        new_agent = str(second.get("agent_id") or "").strip()
        if not second.get("ok") and not new_agent:
            return dict(second, ok=False, agent_id=old or agent_id, created=False), workspace, False
        with self.store.atomic():
            current = self.store.get(conv) or {}
            current_ws = str(current.get("workspace") or "").strip()
            ws_changed = bool(current_ws) and _canonical_path(current_ws) != _canonical_path(workspace)
            if self.store.is_stale(conv) or self.store.bound_agent(conv) != (agent_id or "") or ws_changed:
                self.store.retire_unbound_agent(new_agent, conv)
                raise RuntimeError("此代对话已关闭或已更换目录")
            if not self.store.rebind(conv, old, workspace=str(target)):
                self.store.retire_unbound_agent(new_agent, conv)
                raise RuntimeError("此代对话已关闭")
        drain(self.store, self.runtime, self._log)
        return second, target, True

    def _send(
        self,
        conv: str,
        chat_id: str,
        prompt: str,
        workspace: Path,
        agent_id: str | None,
        pending: dict[str, Path],
        *,
        backend: str,
        mode: str,
        label: str,
        model: str,
        effort: str,
        stop_event: threading.Event | None = None,
        allow_switch: bool = True,
    ) -> dict[str, Any]:
        if stop_event is not None and stop_event.is_set():
            return {"ok": False, "status": "cancelled", "result": "", "agent_id": agent_id or "", "created": False}
        if resolve_workspace_target(str(workspace)) is None:
            raise ExternalInvalid("工作区未获授权")
        editable = mode == "editable"

        def bind(target: str) -> str:
            if editable:
                return f"本轮只允许修改已绑定的工作区 {workspace}，不能换目录。需要修改其他工作区时请另开会话。"
            raw = (target or "").strip()
            if not raw:
                return "切换失败：没有给出目录。当前绑定没有改。"
            if not allow_switch:
                return f"这一轮已经换过目录，继续在 {workspace} 里处理，不要再切换。"
            resolved = resolve_workspace_target(raw)
            if resolved is None:
                return f"切换失败：没有这个工作区（{raw}）。当前绑定没有改。"
            path = Path(resolved).resolve()
            if not path.is_dir():
                return f"切换失败：目录不存在：{path}。当前绑定没有改。"
            try:
                if workspace.resolve() == path:
                    return f"已经在{workspace_label(path)}：{path}。继续在这个目录处理，不要再次切换。"
            except OSError:
                pass
            pending["workspace"] = path
            self.runtime.request_cancel(conv)
            return (
                f"目录存在，已记下切换到{workspace_label(path)}：{path}。本轮会停止。不要再读或改当前目录。"
                "这句话只是换目录时只完成切换；这句话里还有要处理的问题时，会在新目录里重新处理。"
            )

        last = {"line": ""}

        def progress(summary: str) -> None:
            line = (summary or "").replace("\n", " ").strip()
            if line and line != last["line"]:
                last["line"] = line
                self._log(f"外部检查进度 chat_id={chat_id} [{label}] backend={backend}：{line}")

        facts = TurnFacts(
            chat_kind="external",
            sender_open_id="",
            mode="agent",
            workspace=workspace,
            external_label=label,
            external_editable=editable,
        )
        return self.runtime.send(
            prompt,
            backend=backend,
            agent_id=agent_id,
            name=f"{label} {chat_id[-24:]}",
            workspace=workspace,
            chat_key=conv,
            mode="agent",
            model_id=model,
            effort=effort,
            caps={"edit_other_files"} if editable else set(),
            read_only=not editable,
            read_only_mcp=True,
            # 续聊失败时可能已有局部改动，不能在丢失上下文后自动重放修改。
            resume_only=editable and bool(agent_id),
            on_progress=progress,
            on_bind_workspace=bind,
            preamble=turn_context(facts, self.config),
            catalog_hint=True,
            tool_names=EXTERNAL_TOOL_NAMES,
        )
