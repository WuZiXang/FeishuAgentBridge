from __future__ import annotations

import atexit
import os
import queue
import sqlite3
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

from bridge.antigravity.runtime import AntigravityRuntime
from bridge.codex.runtime import CodexRuntime
from bridge.config import (
    ANTIGRAVITY_EFFORTS,
    BACKEND_LABELS,
    backend_of_agent,
    codex_fast_setting,
    load_config,
    mask_proxy_url,
    normalize_backend,
    normalize_codex_fast,
    normalize_proxy_url,
    workspace_label,
    resolve_workspace_target,
    proxy_secret_values,
)
from bridge.cursor.runtime import CursorRuntime
from bridge.external import EXTERNAL_MODES
from bridge.external.api import LocalApi
from bridge.external.turn import ExternalTurns
from bridge.feishu.bot import FeishuBot
from bridge.feishu.group_rows import chat_membership_label, conversation_type, ordered_group_rows, parent_chat_id
from bridge.feishu.mentions import known_display_names
from bridge.feishu.rules import reply_mode_label
from bridge.feishu.topics import public_feishu_text
from bridge.permissions import Permissions
from bridge.router import RuntimeRouter
from bridge.store import SessionStore
from bridge.system.logfile import write_log_line
from bridge.ui.pages import (
    PagesMixin, local_time_label, _CODEX_SPEED_LABELS, _CODEX_SPEED_VALUE, _CURSOR_FAST_LABELS,
    _FAST_VALUE, _GROUP_CODEX_SPEED_LABELS, _GROUP_FAST_LABELS,
)
from bridge.ui.tray import TrayMixin


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except Exception:
                pass


def _hide_console() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


_UNKNOWN_DIRECT_PEER = "单聊（对方身份待确认）"


def _direct_labels(peers, perms):
    if not peers:
        return {}
    names = known_display_names()
    for peer, user in perms.users().items():
        if user["name"] and user["name"] not in {peer, "未命名"}:
            names[peer] = user["name"]
    labels = {}
    for chat, peer in peers.items():
        if not peer:
            labels[chat] = _UNKNOWN_DIRECT_PEER
        elif peer in names:
            labels[chat] = f"单聊：{names[peer]}"
        else:
            labels[chat] = f"单聊：姓名待获取（{peer}）"
    return labels


class BridgeApp(PagesMixin, TrayMixin):
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("飞书桥接")
        self.root.geometry("1240x820")
        self.root.minsize(1220, 720)
        self._detail_chat_id = ""
        self._detail_revision = 0
        self._detail_session: dict | None = None
        self._show_cursor_detail = False

        self.config = load_config()
        self.store = SessionStore()
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        # 三个后端包成一个。对话归谁看对话号，新对话用哪个看群的绑定和全局默认。
        self.runtime = RuntimeRouter(
            CursorRuntime(self.config, log=self._log),
            CodexRuntime(self.config, log=self._log),
            AntigravityRuntime(
                self.config,
                log=self._log,
                on_models_updated=lambda: self.events.put(("antigravity_models", None)),
            ),
            enabled=self.config.enabled_backends,
        )
        from bridge.system import svn_guard

        self._log(svn_guard.install())
        self.perms = Permissions(self.config.owner_open_ids)
        self.bot = FeishuBot(
            self.config,
            self.store,
            self.runtime,
            log=self._log,
            on_sessions_changed=lambda: self.events.put(("sessions", None)),
            on_people_changed=lambda: self.events.put(("people", None)),
            on_status=lambda status: self.events.put(("status", status)),
            perms=self.perms,
        )
        self.external = ExternalTurns(
            self.config,
            self.store,
            self.runtime,
            log=self._log,
            on_sessions_changed=lambda: self.events.put(("sessions", None)),
        )
        self.local_api = LocalApi(self.config, self.external, self.runtime, log=self._log)
        self._busy = False
        self._status_key = "stopped"
        self._closing = False
        self._stop_requested = False
        self._stop_incomplete = False
        self._shutdown_done = False
        self._tray_icon = None
        self._tray_ready = False
        self._tray_hinted = False
        self._hide_when_running = True
        atexit.register(self.shutdown)

        self.status_var = tk.StringVar(value="未运行")
        self.count_var = tk.StringVar(value="对话数: 0")
        self.workspace_var = tk.StringVar(value=str(self.config.workspace))
        self.topic_workspace_var = tk.StringVar(value="")
        self.group_workspace_var = tk.StringVar(value=str(self.config.workspace))
        self.model_var = tk.StringVar(value=self.config.model_id)
        self.cursor_fast_var = tk.StringVar(value=_CURSOR_FAST_LABELS[self.config.cursor_fast])
        self.backend_var = tk.StringVar(value=BACKEND_LABELS[self.config.default_backend])
        self.codex_model_var = tk.StringVar(value=self.config.codex_model)
        self.codex_effort_var = tk.StringVar(value=self.config.codex_effort)
        self.codex_fast_var = tk.StringVar(value=_CODEX_SPEED_LABELS[normalize_codex_fast(self.config.codex_fast) or "false"])
        self.antigravity_model_var = tk.StringVar(value=self.config.antigravity_model)
        self.antigravity_effort_var = tk.StringVar(value=self.config.antigravity_effort)
        self.antigravity_proxy_var = tk.StringVar(value=self.config.antigravity_proxy)
        self.group_backend_var = tk.StringVar(value="跟随默认")
        self.group_model_var = tk.StringVar(value="")
        self.group_effort_var = tk.StringVar(value="")
        self.group_cursor_fast_var = tk.StringVar(value=_GROUP_FAST_LABELS[""])
        self._group_form_backend = self.config.default_backend
        self.group_codex_fast_var = tk.StringVar(value=_GROUP_CODEX_SPEED_LABELS[""])
        self.group_memory_meta = tk.StringVar(value="选中一个群后显示")
        self.user_id_var = tk.StringVar(value="")
        self.user_name_var = tk.StringVar(value="")
        self.user_role_var = tk.StringVar(value="成员")
        self.role_name_var = tk.StringVar(value="")
        self._syncing_selection = False
        self._shown_group_names: dict[str, str] = {}
        self._leaving_groups = False

        self._build_ui()
        self._request_antigravity_models_refresh(use_form_proxy=True)
        self._refresh_sessions()
        self.root.after(100, self._refresh_current_groups)
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self.root.bind("<Unmap>", self._on_unmap)
        self.root.after(200, self._drain_events)
        self.root.after(300, self._start_tray)
        self.root.after(500, self._auto_start)

    def _log(self, message: str) -> None:
        text = str(message).rstrip()
        for value in (self.config.app_secret, self.config.cursor_api_key, *proxy_secret_values(self.config.antigravity_proxy)):
            if value and len(value) >= 6:
                text = text.replace(value, "***")
        self.events.put(("log", text))
        write_log_line(text)

    def _append_log(self, message: str) -> None:
        if self._closing:
            return
        try:
            self.log.configure(state=tk.NORMAL)
            self.log.insert(tk.END, message.rstrip() + "\n")
            if int(self.log.index("end-1c").split(".")[0]) > 1000:
                self.log.delete("1.0", "100.0")
            self.log.see(tk.END)
            self.log.configure(state=tk.DISABLED)
        except tk.TclError:
            pass

    def _set_status(self, status: str, *, force: bool = False) -> None:
        if self._closing:
            return
        mapping = {
            "stopped": "未运行",
            "starting": "启动中",
            "running": "运行中",
            "reconnecting": "重连中",
            "stopping": "停止中",
            "stop_incomplete": "停止未完成",
            "error": "异常",
        }
        if status == "stop_incomplete":
            self._stop_incomplete = True
        elif force and status == "stopped":
            self._stop_incomplete = False
        elif not force:
            # 停机请求中、停机收尾中或停机未完成期间，忽略连接线程排队的全部非强制状态更新（含 reconnecting / stopped）。
            if (
                getattr(self, "_stop_incomplete", False)
                or getattr(self, "_stop_requested", False)
                or self._status_key == "stopping"
            ):
                return
        if status in mapping:
            self._status_key = status
        try:
            self.status_var.set(mapping.get(self._status_key, self._status_key))
        except tk.TclError:
            return
        running = self._status_key == "running"
        starting = self._status_key == "starting"
        reconnecting = self._status_key == "reconnecting"
        stopping = self._status_key == "stopping"
        stop_incomplete = self._status_key == "stop_incomplete"
        try:
            self.start_btn.configure(
                state=tk.DISABLED
                if running or starting or reconnecting or stopping or stop_incomplete or self._busy
                else tk.NORMAL
            )
            self.stop_btn.configure(
                state=tk.NORMAL
                if (running or starting or reconnecting or stop_incomplete) and not stopping
                else tk.DISABLED
            )
        except tk.TclError:
            pass
        if self._hide_when_running and self._status_key == "running":
            self._hide_when_running = False
            self._hide_to_tray()

    def _refresh_sessions(self) -> None:
        if self._closing:
            return
        sessions: list[dict] = []
        try:
            selected = set(self.tree.selection())
            for item in self.tree.get_children():
                self.tree.delete(item)
            sessions = self.store.list_sessions(latest_chat_first=True)
            direct = _direct_labels(self.store.known_direct_chats(), self.perms)
            explicit_defaults = self.store.list_group_defaults()
            reply_modes = self.store.list_group_reply_modes()
            for item in sessions:
                iid = str(item.get("chat_id") or "")
                chat_type = str(item.get("chat_type") or "")
                group_id = parent_chat_id(item)
                agent_id = str(item.get("agent_id") or "")
                if chat_type == "external":
                    ext_backend = (
                        backend_of_agent(agent_id)
                        if agent_id
                        else normalize_backend(item.get("backend"))
                    )
                    backend_shown = BACKEND_LABELS[ext_backend]
                elif agent_id:
                    backend_shown = BACKEND_LABELS[backend_of_agent(agent_id)]
                else:
                    backend_shown = BACKEND_LABELS[self._chat_backend(group_id)]
                topic_raw = str(item.get("workspace") or "")
                if chat_type == "p2p":
                    group_shown = direct.get(group_id, _UNKNOWN_DIRECT_PEER)
                    group_default_shown = "—"
                elif chat_type == "external":
                    group_shown = str(item.get("external_label") or "").strip() or "本机协作"
                    group_default_shown = "—"
                else:
                    group_shown = group_id or "（无群号）"
                    explicit = explicit_defaults.get(group_id, "")
                    if explicit:
                        group_default_shown = workspace_label(explicit)
                    else:
                        group_default_shown = "未设置·跟随默认"
                self.tree.insert(
                    "",
                    tk.END,
                    iid=iid,
                    tags=(str(item["seq"]),),
                    values=(
                        iid,
                        conversation_type(item),
                        self._membership_label(chat_type, group_id),
                        local_time_label(item.get("last_chat_ms")),
                        group_shown,
                        backend_shown,
                        workspace_label(topic_raw or self.config.workspace),
                        group_default_shown,
                        item.get("status") or "",
                        (item.get("last_prompt") or "")[:80],
                    ),
                )
                if iid in selected:
                    self.tree.selection_add(iid)
            self.count_var.set(f"对话数: {len(sessions)}")
            self._refresh_groups(sessions, explicit_defaults, reply_modes, direct)
            if self._archive_revision is not None:
                if self._archive_revision != self.store.archive_revision:
                    self._load_history_page(self._archive_number or 1, keep_selection=True)
                else:
                    self._refresh_history_sources()
        except tk.TclError:
            return
        if self._detail_chat_id:
            if self._detail_chat_id in {str(item.get("chat_id") or "") for item in sessions}:
                self._reload_detail(self._detail_chat_id)
            else:
                self._detail_chat_id = ""
                self._detail_session = None
                self._detail_revision += 1
                self.detail_source_btn.configure(state=tk.DISABLED, text="本地记录")
                self._set_detail_text("对话已关闭。", "选中一行对话后，这里会显示完整聊天过程。")

    def _drain_events(self) -> None:
        if self._closing:
            return
        people_changed = False
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(str(payload))
            elif kind == "sessions":
                self._refresh_sessions()
            elif kind == "people":
                people_changed = True
            elif kind == "status":
                self._set_status(str(payload))
            elif kind == "stop_done":
                complete = bool(payload)
                self._set_status("stopped" if complete else "stop_incomplete", force=True)
            elif kind == "busy":
                self._busy = bool(payload)
                if not self._busy and self._stop_requested and not self._closing:
                    # 启动线程在停机请求到达前刚好退出时，由主线程接力发起停机收尾，绝不卡在「停止中」。
                    self._stop()
                else:
                    self._set_status(self._status_key, force=True)
            elif kind == "detail":
                chat_id, revision, meta, body = payload  # type: ignore[misc]
                if chat_id == self._detail_chat_id and revision == self._detail_revision:
                    self._set_detail_text(body, meta)
            elif kind == "antigravity_models":
                self._sync_antigravity_model_boxes()
        if people_changed and not self._closing:
            self._refresh_sessions()
            if self.notebook.tab(self.notebook.select(), "text").strip() == "用户":
                self._refresh_users(people_only=True)
        if not self._closing:
            try:
                self.root.after(200, self._drain_events)
            except tk.TclError:
                pass

    def _browse_workspace(self) -> None:
        self._browse_into(self.workspace_var)

    def _browse_into(self, target: tk.StringVar) -> None:
        chosen = filedialog.askdirectory(
            title="选择目录",
            initialdir=target.get() or str(self.config.workspace),
        )
        if chosen:
            target.set(chosen)

    def _refresh_groups(
        self,
        sessions: list[dict],
        explicit_defaults: dict[str, str],
        reply_modes: dict[str, str],
        direct: dict[str, str],
    ) -> None:
        selected = set(self.group_tree.selection())
        for item in self.group_tree.get_children():
            self.group_tree.delete(item)
        counts: dict[str, int] = {}
        p2p_chats = set(direct)
        for item in sessions:
            group_id = str(item.get("feishu_chat_id") or "").strip()
            if str(item.get("chat_type") or "") == "p2p":
                if group_id:
                    p2p_chats.add(group_id)
                    counts[group_id] = counts.get(group_id, 0) + 1
                continue
            if group_id:
                counts[group_id] = counts.get(group_id, 0) + 1
        reply_modes = reply_modes or {}
        current = self.bot.current_groups()
        rows = ordered_group_rows(
            [group_id for group_id in counts if group_id not in p2p_chats],
            [group_id for group_id in explicit_defaults if group_id not in p2p_chats],
            [group_id for group_id in reply_modes if group_id not in p2p_chats],
            current,
        )
        shown_ids = {group_id for group_id, _name in rows}
        # 单聊不在飞书的群列表里。有过对话的单聊也列出来，才能给它单独绑后端和模型。
        rows = list(rows) + [(chat, direct.get(chat, _UNKNOWN_DIRECT_PEER)) for chat in sorted(p2p_chats - shown_ids)]
        self._shown_group_names = {group_id: name for group_id, name in rows}
        for group_id, name in rows:
            explicit = explicit_defaults.get(group_id, "")
            is_p2p = group_id in p2p_chats
            if is_p2p:
                shown = "—"
            elif explicit:
                shown = f"{workspace_label(explicit)}    {explicit}"
            else:
                shown = f"未设置    {self.config.workspace}"
            if name:
                shown_name = name
            elif current is not None:
                shown_name = "（无群名）"
            else:
                shown_name = ""
            binding = self.store.get_chat_agent(group_id, self.config.default_backend)
            backend = normalize_backend(binding["backend"] or self.config.default_backend)
            backend_shown = BACKEND_LABELS[backend] + ("" if binding["backend"] else "（默认）")
            if binding["model"]:
                model_shown = binding["model"]
            elif backend == "codex":
                model_shown = (self.config.codex_model or "Codex 默认") + "（默认）"
            elif backend == "antigravity":
                model_shown = (self.config.antigravity_model or "Antigravity 默认") + "（默认）"
            else:
                model_shown = self.config.model_id + "（默认）"
            self.group_tree.insert(
                "",
                tk.END,
                iid=group_id,
                values=(
                    shown_name,
                    group_id,
                    backend_shown,
                    model_shown,
                    shown,
                    "—" if is_p2p else reply_mode_label(reply_modes.get(group_id, "topic")),
                    counts.get(group_id, 0),
                ),
            )
            if group_id in selected:
                self.group_tree.selection_add(group_id)

    def _p2p_label(self, feishu_chat_id: str) -> str:
        return _direct_labels({feishu_chat_id: self.store.get_chat_peer(feishu_chat_id)}, self.perms)[feishu_chat_id]

    def _membership_label(self, kind: str, parent: str) -> str:
        if kind not in ("group", "topic") or not parent:
            return "—"
        return chat_membership_label(kind, parent, self.bot.group_still_joined(parent),
                                     self.bot.group_display_name(parent))

    def _history_source(self, kind: str, parent: str, external_label: str = "") -> str:
        if kind == "external":
            return (external_label or "").strip() or "本机协作"
        if kind == "p2p":
            return self._p2p_label(parent)
        if not parent:
            return "所属会话未记录"
        name = self.bot.group_display_name(parent)
        if self.bot.group_still_joined(parent) is False:
            return f"{name}（已退群）" if name else "已退群（群名未记录）"
        return name or "群名未记录"

    def _chat_backend(self, feishu_chat_id: str) -> str:
        binding = self.store.get_chat_agent(feishu_chat_id)
        return normalize_backend(binding["backend"] or self.config.default_backend)

    def _apply_settings(self) -> None:
        form = self._read_settings_form()
        if form is None:
            return
        old_workspace = self.config.workspace
        old_codex_fast = self.config.codex_fast
        old_agy_proxy = self.config.antigravity_proxy
        if form["default_backend"] != self.config.default_backend:
            self.store.remember_model_backends(self.config.default_backend)
        for key, value in form.items():
            setattr(self.config, key, value)
        self.config.save_user_settings()
        self._refresh_settings_info()
        self._sync_antigravity_model_boxes()
        if self.config.antigravity_proxy != old_agy_proxy:
            self._request_antigravity_models_refresh()
        self._log(
            f"已保存默认工作区={form['workspace']} 默认后端={BACKEND_LABELS[form['default_backend']]} "
            f"Cursor 模型={form['model_id']} Codex 模型={form['codex_model'] or '默认'} "
            f"Antigravity 模型={form['antigravity_model'] or '默认'} "
            f"Antigravity 代理={mask_proxy_url(form['antigravity_proxy']) or '直连'}。"
            f"Cursor Fast={self.cursor_fast_var.get()} Codex 速度={self.codex_fast_var.get()}。"
        )
        if form["workspace"].resolve() != old_workspace.resolve():
            self._log(f"原默认工作区是 {old_workspace}")
        if self.config.codex_fast != old_codex_fast:
            if self.config.codex_fast:
                self._log(f"全局 Codex 速度已设为 {self.codex_fast_var.get()}。跟随全局设置的群，已有对话请用 /newchat 新开以请求该档位。")
            else:
                self._log("全局 Codex 速度已设为标准。跟随全局设置的群从下一轮起停止请求 Fast / Ultrafast。")
        self._refresh_sessions()

    def _auto_start(self) -> None:
        """这次打开窗口时启动一次。点过停止后不再自动拉起。"""
        if self._closing or self._stop_requested or self._busy:
            return
        if self.bot.running or self.bot.want_running:
            return
        self._log("窗口已打开，开始监听")
        self._start(interactive=False)

    def _start(self, *, interactive: bool = True) -> None:
        if self._closing or self._busy or self.bot.running or self.bot.want_running:
            return
        if not interactive and self._stop_requested:
            return
        self.config.workspace = Path(self.workspace_var.get().strip())
        self.config.model_id = self.model_var.get().strip() or self.config.model_id
        self.config.cursor_fast = _FAST_VALUE.get(self.cursor_fast_var.get(), "")
        backend = normalize_backend(
            {label: key for key, label in BACKEND_LABELS.items()}.get(self.backend_var.get(), "cursor")
        )
        if backend != self.config.default_backend:
            self.store.remember_model_backends(self.config.default_backend)
        self.config.default_backend = backend
        self.config.codex_model = self.codex_model_var.get().strip()
        self.config.codex_effort = self.codex_effort_var.get().strip().lower()
        self.config.codex_fast = codex_fast_setting(_CODEX_SPEED_VALUE[self.codex_fast_var.get()])
        self.config.antigravity_model = self.antigravity_model_var.get().strip()
        agy_effort = self.antigravity_effort_var.get().strip().lower()
        try:
            if agy_effort and agy_effort not in ANTIGRAVITY_EFFORTS:
                raise RuntimeError("Antigravity 思考强度须留空，或填 low、medium、high、xhigh、max")
            self.config.antigravity_effort = agy_effort
            self.config.antigravity_proxy = normalize_proxy_url(self.antigravity_proxy_var.get())
            self.config.validate_for_start()
            self.config.save_user_settings()
        except Exception as exc:
            self._log(str(exc))
            if interactive:
                messagebox.showerror("无法启动", str(exc))
            return
        self._stop_requested = False
        self._busy = True
        self._set_status("starting")

        def work() -> None:
            cancelled = False
            release_ok = True
            try:
                if self._closing or self._stop_requested:
                    cancelled = True
                    return
                self.bot.mark_listen_start()
                self.runtime.start()
                if self._closing or self._stop_requested:
                    cancelled = True
                    release_ok = self._release_runtime()
                    return
                self.bot.start()
                if self._closing or self._stop_requested:
                    cancelled = True
                    release_ok = self._release_runtime()
                    return
                try:
                    self.local_api.start()
                except Exception as exc:
                    self._log(f"外部检查接口没有启动，飞书照常可用: {exc}")
                if self._closing or self._stop_requested:
                    cancelled = True
                    release_ok = self._release_runtime()
                    return
            except Exception as exc:
                if self._closing or self._stop_requested or str(exc) == "启动已取消":
                    cancelled = True
                    release_ok = self._release_runtime()
                else:
                    self._log(f"启动失败: {exc}")
                    release_ok = self._release_runtime()
                    self.events.put(("status", "error" if release_ok else "stop_incomplete"))
            finally:
                if not cancelled and (self._closing or self._stop_requested):
                    cancelled = True
                    release_ok = self._release_runtime()
                if cancelled:
                    if not self._closing:
                        self._stop_requested = False
                    self.events.put(("stop_done", release_ok))
                self.events.put(("busy", False))

        threading.Thread(target=work, name="bridge_start", daemon=True).start()

    def _safe_log(self, message: str) -> None:
        try:
            self._log(message)
        except Exception:
            pass

    def _release_runtime(self) -> bool:
        complete = True
        try:
            self.local_api.stop()
        except Exception as exc:
            complete = False
            self._safe_log(f"关闭外部检查接口失败: {exc}")
        try:
            self.bot.stop()
        except Exception as exc:
            complete = False
            self._safe_log(f"停止飞书连接失败: {exc}")
        try:
            if self.runtime.stop() is False:
                complete = False
                self._safe_log("停止后端未完全完成：仍有拉起中或尚未退出的子进程，请稍后重试停止或重启飞书桥")
        except Exception as exc:
            complete = False
            self._safe_log(f"停止后端失败: {exc}")
        return complete

    def _stop(self) -> None:
        if self._closing:
            return
        self._stop_requested = True
        self.runtime.request_stop()
        if self._busy:
            if self._status_key == "starting":
                self._set_status("stopping", force=True)
            return
        self._busy = True
        self._set_status("stopping", force=True)

        def work() -> None:
            complete = False
            try:
                complete = self._release_runtime()
            except Exception as exc:
                self._safe_log(f"停止失败: {exc}")
            finally:
                self._stop_requested = False
                self.events.put(("stop_done", complete))
                self.events.put(("busy", False))

        threading.Thread(target=work, name="bridge_stop", daemon=True).start()

    def _selected_chat_ids(self) -> list[str]:
        try:
            return [str(item) for item in self.tree.selection()]
        except tk.TclError:
            return []

    def _bind_selected_workspace(self) -> None:
        items = self._selected_chat_ids()
        if not items:
            messagebox.showinfo("改话题目录", "请先在话题表里选中一行")
            return
        workspace = Path(self.topic_workspace_var.get().strip())
        if resolve_workspace_target(str(workspace)) is None:
            messagebox.showerror("改话题目录", "请先在 config.json 的 extra_workspaces 中添加现有工作区。")
            return
        if not messagebox.askyesno(
            "改话题目录",
            f"把选中的 {len(items)} 条话题改到:\n{workspace}\n\n"
            "这些话题当前的对话上下文会结束，下一条留言在新目录重新开始。\n"
            "只改这几条话题，不改群默认，也不改单聊默认。",
        ):
            return

        def work() -> None:
            for chat_id in items:
                try:
                    note = self.bot.rebind_workspace(chat_id, workspace)
                    self._log(note.replace("\n", " "))
                except Exception as exc:
                    self._log(f"绑定失败 {chat_id}: {exc}")
            self.events.put(("sessions", None))

        threading.Thread(target=work, daemon=True).start()

    def _selected_group_ids(self) -> list[str]:
        try:
            return [str(item) for item in self.group_tree.selection()]
        except tk.TclError:
            return []

    def _bind_selected_group_default(self) -> None:
        items = self._selected_group_ids()
        if not items:
            messagebox.showinfo("改群默认", "请先在群默认表里选中一个群")
            return
        workspace = Path(self.group_workspace_var.get().strip())
        if resolve_workspace_target(str(workspace)) is None:
            messagebox.showerror("改群默认", "请先在 config.json 的 extra_workspaces 中添加现有工作区。")
            return
        if not messagebox.askyesno(
            "改群默认",
            f"把选中的 {len(items)} 个群以后的新话题默认改为:\n{workspace}\n\n"
            "已经在聊的话题不会改。",
        ):
            return
        for group_id in items:
            try:
                self.store.set_group_default(group_id, str(workspace.resolve()))
                self._log(f"群 {group_id} 默认目录改为 {workspace.resolve()}")
            except Exception as exc:
                self._log(f"改群默认失败 {group_id}: {exc}")
        self._refresh_sessions()

    def _refresh_lists(self) -> None:
        self._refresh_sessions()
        self._refresh_current_groups()

    def _refresh_current_groups(self) -> None:
        if self._closing:
            return

        def work() -> None:
            try:
                self.bot.refresh_current_groups()
            except Exception as exc:
                self._log(f"拉取当前群失败: {public_feishu_text(exc)}")

        threading.Thread(target=work, daemon=True).start()

    def _leave_selected_groups(self) -> None:
        items = self._selected_group_ids()
        if not items:
            messagebox.showinfo("退出群", "请先在群表里选中要退出的群")
            return
        if self._leaving_groups:
            messagebox.showinfo("退出群", "正在退出上一批，等这一批结束再点")
            return
        lines = [self._shown_group_names.get(group_id) or group_id for group_id in items]
        if not messagebox.askyesno(
            "退出群",
            "让这个机器人退出选中的群？\n\n" + "\n".join(lines),
        ):
            return
        self._leaving_groups = True

        def work() -> None:
            try:
                notes = self.bot.leave_groups(items)
            except Exception as exc:
                self._log(f"退出群失败: {public_feishu_text(exc)}")
                return
            finally:
                self._leaving_groups = False
            for note in notes:
                self._log(note)
            self.events.put(("sessions", None))

        threading.Thread(target=work, daemon=True).start()

    def _set_selected_reply_mode(self, mode: str) -> None:
        items = self._selected_group_ids()
        if not items:
            messagebox.showinfo("回复方式", "请先在群默认表里选中一个群")
            return
        label = reply_mode_label(mode)
        if mode == "group":
            detail = "之后只有 @ 机器人才会回复，回复直接出现在群里，不再另开话题。已经开着的话题里也要 @。"
        else:
            detail = "之后 @ 机器人会把回复放进话题。话题里接着说也要 @ 才会回复。"
        if not messagebox.askyesno("回复方式", f"把选中的 {len(items)} 个群改为{label}。\n\n{detail}"):
            return
        for group_id in items:
            try:
                note = self.bot.set_group_reply_mode(group_id, mode)
                self._log(note.replace("\n", " "))
            except Exception as exc:
                self._log(f"改回复方式失败 {group_id}: {exc}")
        self._refresh_sessions()

    def _close_selected(self) -> None:
        items = [(chat, int(self.tree.item(chat, "tags")[0])) for chat in self._selected_chat_ids()]
        if not items:
            messagebox.showinfo("关闭对话", "请先选中一行对话")
            return
        self._close_chats(items)

    def _reset_selected(self) -> None:
        items = [(chat, int(self.tree.item(chat, "tags")[0])) for chat in self._selected_chat_ids()]
        if not items:
            messagebox.showinfo("重开对话", "请先选中一行对话")
            return
        if not messagebox.askyesno(
            "重开对话",
            "将结束这个对话当前的上下文，下一条留言从新对话开始。本地记录保留，仍可在这里查看。确定吗？",
        ):
            return
        self._close_chats(items)

    def _close_all(self) -> None:
        items = [(item["chat_id"], item["seq"]) for item in self.store.list_sessions()]
        if not items:
            return
        if not messagebox.askyesno("全部关闭", f"确定关闭全部 {len(items)} 个对话？"):
            return
        self._close_chats(items)

    def _close_chats(self, targets: list[tuple[str, int]]) -> None:
        def work() -> None:
            for chat_id, seq in targets:
                try:
                    if self.bot.close_chat(chat_id, expected_seq=seq):
                        self._log(f"已关闭对话 {chat_id} 第 {seq} 代")
                except Exception as exc:
                    self._log(f"关闭对话失败 {chat_id}: {exc}")
            self.events.put(("sessions", None))

        threading.Thread(target=work, daemon=True).start()

    def _on_select_session(self, _event: object = None) -> None:
        items = self._selected_chat_ids()
        if not items:
            return
        chat_id = str(items[0])
        session = self.store.get(chat_id) or {}
        topic_path = str(session.get("workspace") or "").strip()
        if topic_path:
            self.topic_workspace_var.set(topic_path)
        group_id = str(session.get("feishu_chat_id") or "").strip()
        if group_id and str(session.get("chat_type") or "") != "p2p":
            self._syncing_selection = True
            try:
                if self.group_tree.exists(group_id):
                    self.group_tree.selection_set(group_id)
                    self.group_tree.see(group_id)
                    self._fill_group_entry(group_id)
            except tk.TclError:
                pass
            self._syncing_selection = False
        self._reload_detail(chat_id)

    def _on_select_group(self, _event: object = None) -> None:
        if self._syncing_selection:
            return
        items = self._selected_group_ids()
        if not items:
            return
        self._fill_group_entry(str(items[0]))

    def _fill_group_entry(self, group_id: str) -> None:
        explicit = self.store.get_group_default(group_id)
        self.group_workspace_var.set(explicit or str(self.config.workspace))
        self._fill_group_agent(group_id)

    def _reload_selected_detail(self) -> None:
        items = self._selected_chat_ids()
        if not items:
            messagebox.showinfo("对话详情", "请先选中一行对话")
            return
        self._reload_detail(str(items[0]), refresh=True)

    def _toggle_detail_source(self) -> None:
        selected = self._selected_chat_ids()
        if selected and selected[0] == self._detail_chat_id:
            self._reload_detail(self._detail_chat_id, refresh=True, show_cursor=not self._show_cursor_detail)

    def _reload_detail(self, chat_id: str, *, refresh: bool = False, show_cursor: bool | None = None) -> None:
        session = self.store.get(chat_id)
        if not refresh and chat_id == self._detail_chat_id and session == self._detail_session:
            # 重建列表也会触发选中事件。其它会话的变化无需重画这条详情。
            return
        current = session or {}
        previous = self._detail_session or {}
        agent_id = str(current.get("agent_id") or "")
        has_cursor = bool(agent_id) and backend_of_agent(agent_id) == "cursor"
        if show_cursor is not None:
            self._show_cursor_detail = has_cursor and show_cursor
        elif chat_id != self._detail_chat_id or (agent_id, current.get("seq")) != (
            str(previous.get("agent_id") or ""), previous.get("seq")
        ):
            self._show_cursor_detail = has_cursor and not current.get("has_prior_agent_turns")
        self._detail_chat_id = chat_id
        self._detail_session = session
        self._detail_revision += 1
        source_action = "查看本地记录" if self._show_cursor_detail else "查看 Cursor 原文"
        self.detail_source_btn.configure(state=tk.NORMAL if has_cursor else tk.DISABLED,
                                         text=source_action if has_cursor else "本地记录")
        self._render_local_detail(session)
        if not self._show_cursor_detail or (not self.runtime.started and not refresh):
            return
        revision = self._detail_revision

        def work() -> None:
            try:
                if self._closing or self._stop_requested:
                    return
                if not self.runtime.started:
                    raise RuntimeError("监听未启动，只显示本地记录。点「启动监听」后可拉取 Cursor 原文。")
                workspace = Path((session or {}).get("workspace") or self.config.workspace)
                items = self.runtime.list_transcript(agent_id, workspace=workspace)
                body = _format_cursor_turns(items)
                if not body.strip():
                    return
                ext_meta = _external_detail_summary(session) if str((session or {}).get("chat_type") or "") == "external" else ""
                meta = (
                    f"Cursor 原文  chat_id={chat_id}  "
                    + (f"{ext_meta}  " if ext_meta else "")
                    + f"agent_id={agent_id}  共 {len(items)} 条"
                )
                self.events.put(("detail", (chat_id, revision, meta, body)))
            except Exception as exc:
                ext_meta = _external_detail_summary(session) if str((session or {}).get("chat_type") or "") == "external" else ""
                self.events.put(
                    (
                        "detail",
                        (
                            chat_id,
                            revision,
                            f"本地记录  chat_id={chat_id}  " + (f"{ext_meta}  " if ext_meta else "") + f"agent_id={agent_id}",
                            _format_local_turns(session)
                            + f"\n\n[未能拉取 Cursor 原文: {exc}]",
                        ),
                    )
                )

        threading.Thread(target=work, name="load_detail", daemon=True).start()

    def _render_local_detail(self, session: dict | None) -> None:
        if session is None:
            self._set_detail_text("找不到这行对话。", "对话详情")
            return
        group_id = parent_chat_id(session)
        chat_type = str(session.get("chat_type") or "")
        if chat_type == "p2p":
            group_text = self._p2p_label(group_id)
        elif chat_type == "external":
            group_text = _external_detail_summary(session)
        elif group_id:
            explicit = self.store.get_group_default(group_id)
            group_text = (
                f"群 {group_id}  群默认={explicit or '未设置，新话题用 ' + str(self.config.workspace)}"
            )
        else:
            group_text = "无群号"
        meta = (
            f"{conversation_type(session)} {session.get('chat_id') or ''}  {group_text}  "
            f"话题目录={session.get('workspace') or self.config.workspace}  "
            f"agent_id={session.get('agent_id') or '尚未创建'}  "
            f"状态={session.get('status') or ''}  "
            f"所在群={self._membership_label(chat_type, group_id)}  "
            f"更新={session.get('updated_at') or ''}"
        )
        turns = session.get("turns") or []
        count = len(turns) or sum(bool(session.get(key)) for key in ("last_prompt", "last_result"))
        meta = f"本地聊天记录  共 {count} 条    {meta}"
        self._set_detail_text(_format_local_turns(session), meta)

    def _set_detail_text(self, body: str, meta: str | None = None) -> None:
        if self._closing:
            return
        try:
            if meta is not None:
                self.detail_meta.set(meta)
            self.detail.configure(state=tk.NORMAL)
            self.detail.delete("1.0", tk.END)
            self.detail.insert(tk.END, body or "")
            self.detail.configure(state=tk.DISABLED)
        except tk.TclError:
            pass

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._closing = True
        self._stop_requested = True
        self._stop_tray()
        self._release_runtime()

    def _quit_app(self) -> None:
        self.shutdown()
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)


ROLE_LABELS = {
    "user": "用户",
    "assistant": "Agent",
}


def _external_detail_summary(session: dict | None) -> str:
    item = session or {}
    ext_label = str(item.get("external_label") or "").strip() or "本机协作"
    ext_agent = str(item.get("agent_id") or "")
    ext_backend = (
        backend_of_agent(ext_agent)
        if ext_agent
        else normalize_backend(item.get("backend"))
    )
    ext_model = str(item.get("external_model") or "").strip()
    ext_effort = (
        str(item.get("external_effort") or "").strip()
        if ext_backend in {"codex", "antigravity"}
        else ""
    )
    spec = BACKEND_LABELS[ext_backend]
    if ext_model:
        spec += f" · {ext_model}"
    if ext_effort:
        spec += f" {ext_effort}"
    latest = next((t for t in reversed(item.get("turns") or []) if t.get("role") == "user"), {})
    mode = EXTERNAL_MODES.get(latest.get("external_mode"))
    return f"{ext_label} 外部检查（{spec}）" + (f" 最近一轮{mode}" if mode else "")


def _format_local_turns(session: dict | None) -> str:
    if not session:
        return "没有会话数据。"
    turns = session.get("turns") or []
    if turns:
        blocks = []
        for item in turns:
            role = str(item.get("role") or "消息")
            if role == "assistant":
                role = BACKEND_LABELS.get(item.get("backend"), "助手")
            else:
                role = ROLE_LABELS.get(role, role)
            if mode := EXTERNAL_MODES.get(item.get("external_mode")):
                role += f"（{mode}）"
            at = item.get("at") or ""
            text = item.get("text") or ""
            blocks.append(f"========== {role} {at} ==========\n{text}")
        return "\n\n".join(blocks)
    prompt = session.get("last_prompt") or ""
    result = session.get("last_result") or ""
    if not prompt and not result:
        return "这个对话还没有聊天记录。新产生的问答会显示在这里。"
    parts = []
    if prompt:
        parts.append(f"========== 用户 ==========\n{prompt}")
    if result:
        parts.append(f"========== 助手 ==========\n{result}")
    return "\n\n".join(parts)


def _format_cursor_turns(items: list) -> str:
    blocks = []
    for item in items:
        role = str(item.get("role") or "message")
        label = ROLE_LABELS.get(role, role)
        text = (item.get("text") or "").strip()
        if not text:
            continue
        blocks.append(f"========== {label} ==========\n{text}")
    return "\n\n".join(blocks)


def run(argv: list[str]) -> int:
    _configure_stdio()
    _hide_console()
    from bridge.system import single_instance

    if not single_instance.acquire():
        pid = single_instance.holder_pid()
        text = "这个目录的飞书桥已经在运行" + (f"（pid={pid}）" if pid else "") + "，这一份没有启动。"
        write_log_line(text)
        notice = tk.Tk()
        notice.withdraw()
        messagebox.showerror("无法启动", text + "\n要重新打开，先退出已经在运行的那一份，或者运行 restart_app.py。")
        notice.destroy()
        return 1
    root = tk.Tk()
    try:
        app = BridgeApp(root)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        root.withdraw()
        write_log_line(f"启动失败: {exc}")
        messagebox.showerror("启动失败", str(exc))
        root.destroy()
        return 1
    if "--listen" in argv:
        root.after(400, app._start)
    try:
        root.mainloop()
    finally:
        app.shutdown()
    return 0
