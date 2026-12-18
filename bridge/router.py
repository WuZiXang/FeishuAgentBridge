"""Route new turns to enabled backends and keep existing sessions on their original backend."""
from __future__ import annotations

import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from bridge.config import backend_of_agent
from bridge.paths import INBOX_DIR, outbox_root
from bridge.system import svn_guard


def _chat_dir(path: Path, root: Path) -> Path:
    path = Path(path)
    if path.is_symlink() or path.is_junction() or not path.is_dir() or path.resolve().parent != root.resolve():
        raise ValueError("无效的聊天附件目录")
    return path.resolve()


class RuntimeRouter:
    def __init__(
        self, cursor: Any, codex: Any, antigravity: Any = None, *, enabled: Iterable[str] | None = None
    ) -> None:
        self.cursor = cursor
        self.codex = codex
        self.antigravity = antigravity
        installed = {"cursor": cursor, "codex": codex, "antigravity": antigravity}
        names = (name for name, runtime in installed.items() if runtime is not None) if enabled is None else enabled
        self._enabled: dict[str, Any] = {}
        for name in names:
            runtime = installed.get(name)
            if runtime is None:
                raise ValueError(f"后端不可用：{name}")
            self._enabled[name] = runtime
        if not self._enabled:
            raise ValueError("请至少启用一个后端")
        self._lock = threading.RLock()
        self._running = False

    def _default_name(self) -> str:
        first = next(iter(self._enabled))
        config = getattr(self._enabled[first], "config", None)
        name = getattr(config, "default_backend", None)
        return name if name in self._enabled else first

    def _backend(self, name: str) -> Any:
        if name not in self._enabled:
            raise RuntimeError(f"后端 {name} 未启用，请检查 enabled_backends")
        return self._enabled[name]

    @property
    def started(self) -> bool:
        return self._running and any(runtime.started for runtime in self._enabled.values())

    def backend_ready(self, backend: str) -> bool:
        target = self._enabled.get(backend)
        return bool(self._running and target is not None and target.started)

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            try:
                for runtime in self._enabled.values():
                    runtime.start()
                if not self._backend(self._default_name()).started:
                    raise RuntimeError(f"默认后端 {self._default_name()} 未启动，请检查安装路径和日志")
                self._running = True
            except Exception:
                self.stop()
                raise

    def request_stop(self) -> None:
        self._running = False
        for runtime in self._enabled.values():
            runtime.request_stop()

    def stop(self) -> bool:
        with self._lock:
            self._running = False
            complete = True
            errors = []
            for runtime in reversed(self._enabled.values()):
                try:
                    if runtime.stop() is False:
                        complete = False
                except Exception as exc:
                    errors.append(exc)
            if errors:
                raise ExceptionGroup("后端停止失败", errors)
            return complete

    def backend_of(self, agent_id: str | None) -> str:
        return backend_of_agent(agent_id) if agent_id else self._default_name()

    def send(
        self,
        prompt: str,
        *,
        backend: str = "",
        effort: str = "",
        caps: Any = None,
        read_only: bool = False,
        inbox: Path | None = None,
        outbox: Path | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        agent_id = kwargs.get("agent_id")
        name = backend_of_agent(agent_id) if agent_id else (backend or self._default_name())
        target = self._backend(name)
        if not self.backend_ready(name):
            raise RuntimeError(f"后端 {name} 尚未启动，请检查安装路径和日志")
        if name != "cursor":
            kwargs["effort"] = effort
        if name == "antigravity" and inbox is not None:
            kwargs["inbox"] = _chat_dir(inbox, INBOX_DIR)
        if name != "cursor" and outbox is not None and {"send_txt", "send_files"}.intersection(caps or ()):
            kwargs["outbox"] = _chat_dir(outbox, outbox_root())
        # 续聊按本轮的权限重新选择工具和沙箱，不继承上一个发言人的授权。
        read_only = read_only or "edit_other_files" not in (caps or ())
        settings = getattr(target, "config", None)
        allowed = not read_only and "svn_commit" in (caps or ()) and getattr(settings, "allow_svn_commit", False)
        ticket = svn_guard.enter(kwargs.get("workspace"), allowed)
        try:
            return target.send(prompt, caps=caps, read_only=read_only, **kwargs)
        finally:
            svn_guard.leave(ticket)

    def is_running(self, chat_key: str) -> bool:
        return any(runtime.is_running(chat_key) for runtime in self._enabled.values())

    def request_cancel(self, chat_key: str, *, wait: bool = True) -> bool:
        stopped = False
        for runtime in self._enabled.values():
            stopped = runtime.request_cancel(chat_key, wait=wait) or stopped
        return stopped

    def _owner(self, agent_id: str) -> Any:
        return self._backend(self.backend_of(agent_id))

    def delete(self, agent_id: str) -> str:
        return self._owner(agent_id).delete(agent_id)

    def usage_text(self, agent_id: str, workspace: Path | None = None) -> str:
        return self._owner(agent_id).usage_text(agent_id, workspace=workspace)

    def reload_agent(self, agent_id: str, workspace: Path | None = None) -> None:
        self._owner(agent_id).reload_agent(agent_id, workspace)

    def list_transcript(self, agent_id: str, workspace: Path | None = None) -> list[dict[str, Any]]:
        return self._owner(agent_id).list_transcript(agent_id, workspace=workspace)

    def list_model_lines(self, backend: str = "") -> list[str]:
        return self._backend(backend or self._default_name()).list_model_lines()
