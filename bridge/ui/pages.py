"""窗口的版面：顶上一条常驻的运行条，下面按用途分页。

运行条：启动、停止、状态。
对话：话题列表和选中对话的完整过程。
群：机器人所在的群（和有记录的单聊），改默认目录、回复方式、绑定的后端和模型。
用户：谁能用、是什么角色、单独加减哪些能力项；角色各有哪些能力项。
设置：新对话的默认工作区、默认后端、三个后端各自的默认模型与代理。
日志：运行日志，同时写在 data\\state\\bridge.log。
"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from types import SimpleNamespace
from typing import Any

from bridge.antigravity.locate import (
    cached_models as cached_antigravity_models,
    find_antigravity,
    refresh_models_async as refresh_antigravity_models_async,
)
from bridge.codex.locate import find_codex, list_models
from bridge.config import (
    ANTIGRAVITY_EFFORT_CHOICES,
    ANTIGRAVITY_EFFORTS,
    BACKEND_LABELS,
    BACKENDS,
    CODEX_EFFORT_CHOICES,
    codex_fast_setting,
    mask_proxy_url,
    normalize_backend,
    normalize_proxy_url,
)
from bridge.feishu.group_rows import conversation_type, parent_chat_id
from bridge.feishu.mentions import known_display_names
from bridge.permissions import ADMIN_ROLE, CAPABILITIES, DEFAULT_ROLE

_BACKEND_CHOICES = ["跟随默认", *[BACKEND_LABELS[item] for item in BACKENDS]]
_LABEL_TO_BACKEND = {BACKEND_LABELS[item]: item for item in BACKENDS}
_GROUP_FAST_LABELS = {"": "跟随全局", "true": "开启", "false": "关闭"}
_CURSOR_FAST_LABELS = {**_GROUP_FAST_LABELS, "": "跟随模型配置"}
_FAST_VALUE = {"开启": "true", "关闭": "false"}
_CODEX_SPEED_LABELS = {"false": "标准", "true": "Fast", "ultrafast": "Ultrafast"}
_GROUP_CODEX_SPEED_LABELS = {"": "跟随全局", **_CODEX_SPEED_LABELS}
_CODEX_SPEED_VALUE = {label: value for value, label in _GROUP_CODEX_SPEED_LABELS.items()}
# 单个用户在角色之上的加减。
_FOLLOW, _ALLOW, _DENY = "按角色", "单独开", "单独关"


def local_time_label(value: str | int | None) -> str:
    try:
        if isinstance(value, str):
            at = datetime.fromisoformat(value).astimezone()
        elif isinstance(value, int):
            at = datetime.fromtimestamp(value / 1000)
        else:
            return "未记录"
        return at.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return "未记录"


def _scrolled_tree(parent: tk.Misc, columns: tuple[str, ...], headings: dict[str, str], widths: dict[str, int],
                   *, height: int, stretch: set[str]) -> ttk.Treeview:
    frame = ttk.Frame(parent)
    frame.pack(fill=tk.BOTH, expand=True)
    tree = ttk.Treeview(frame, columns=columns, show="headings", height=height)
    for key in columns:
        tree.heading(key, text=headings[key])
        tree.column(key, width=widths[key], stretch=key in stretch, anchor=tk.W)
    scroll_y = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
    scroll_x = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, command=tree.xview)
    tree.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
    tree.grid(row=0, column=0, sticky="nsew")
    scroll_y.grid(row=0, column=1, sticky="ns")
    scroll_x.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    return tree


class PagesMixin:
    _editing_user_id = ""
    _role_baseline: tuple | None = None
    # ------------------------------------------------------------------ 总版面

    def _build_ui(self) -> None:
        bar = ttk.Frame(self.root, padding=(10, 8))
        bar.pack(fill=tk.X)
        self.start_btn = ttk.Button(bar, text="启动监听", command=self._start)
        self.start_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(bar, text="停止", command=self._stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(6, 14))
        ttk.Label(bar, text="状态：").pack(side=tk.LEFT)
        ttk.Label(bar, textvariable=self.status_var, width=8).pack(side=tk.LEFT)
        ttk.Label(bar, textvariable=self.count_var).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Button(bar, text="退出并断开", command=self._quit_app).pack(side=tk.RIGHT)
        ttk.Button(bar, text="缩到托盘", command=self._hide_to_tray).pack(side=tk.RIGHT, padx=(0, 6))

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        pages = (
            ("对话", self._build_chats_page),
            ("已关闭", self._build_history_page),
            ("群", self._build_groups_page),
            ("用户", self._build_users_page),
            ("设置", self._build_settings_page),
            ("日志", self._build_log_page),
        )
        for title, build in pages:
            page = ttk.Frame(self.notebook, padding=8)
            self.notebook.add(page, text=f"  {title}  ")
            build(page)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self._log(
            f"工作区={self.config.workspace} 默认后端={BACKEND_LABELS[self.config.default_backend]} "
            f"Cursor 模型={self.config.model_id} app_id={self.config.app_id or '未配置'}"
        )

    def _on_tab_changed(self, _event: object = None) -> None:
        try:
            title = self.notebook.tab(self.notebook.select(), "text").strip()
        except tk.TclError:
            return
        if title == "已关闭":
            self._load_history_page(1)
        elif self._archive_revision is not None:
            self._archive_revision = None
            self.history_tree.delete(*self.history_tree.get_children())
            self._archive_page_rows.clear()
            self._history_text("")
        if title == "用户":
            self._refresh_users()
        elif title in {"群", "设置"}:
            self._sync_antigravity_model_boxes()
            self._request_antigravity_models_refresh(use_form_proxy=(title == "设置"))

    # ------------------------------------------------------------------ 对话

    def _build_chats_page(self, page: ttk.Frame) -> None:
        panes = ttk.Panedwindow(page, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True)

        top = ttk.Frame(panes)
        columns = (
            "topic_id",
            "chat_type",
            "membership",
            "last_chat_ms",
            "group_id",
            "backend",
            "topic_workspace",
            "group_default",
            "status",
            "last_prompt",
        )
        self.tree = _scrolled_tree(
            top,
            columns,
            {
                "topic_id": "对话 ID",
                "group_id": "群 ID / 单聊对象",
                "chat_type": "类型",
                "backend": "后端",
                "topic_workspace": "对话目录",
                "group_default": "群默认",
                "status": "状态",
                "membership": "所在群",
                "last_chat_ms": "最后聊天时间",
                "last_prompt": "最后一句",
            },
            {
                "topic_id": 230,
                "group_id": 200,
                "chat_type": 70,
                "backend": 60,
                "topic_workspace": 120,
                "group_default": 130,
                "status": 64,
                "membership": 170,
                "last_chat_ms": 150,
                "last_prompt": 220,
            },
            height=8,
            stretch={"last_prompt"},
        )
        self.tree.bind("<<TreeviewSelect>>", self._on_select_session)
        edit = ttk.Frame(top, padding=(0, 6, 0, 0))
        edit.pack(fill=tk.X)
        ttk.Label(edit, text="对话目录").pack(side=tk.LEFT)
        ttk.Entry(edit, textvariable=self.topic_workspace_var).pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)
        ttk.Button(edit, text="浏览", command=lambda: self._browse_into(self.topic_workspace_var)).pack(side=tk.LEFT)
        ttk.Button(edit, text="改选中对话的目录", command=self._bind_selected_workspace).pack(side=tk.LEFT, padx=(6, 0))
        actions = ttk.Frame(top, padding=(0, 6, 0, 0))
        actions.pack(fill=tk.X)
        ttk.Button(actions, text="关闭选中", command=self._close_selected).pack(side=tk.LEFT)
        ttk.Button(actions, text="重开选中", command=self._reset_selected).pack(side=tk.LEFT, padx=6)
        ttk.Button(actions, text="全部关闭", command=self._close_all).pack(side=tk.LEFT)
        ttk.Button(actions, text="刷新详情", command=self._reload_selected_detail).pack(side=tk.RIGHT)
        self.detail_source_btn = ttk.Button(
            actions, text="本地记录", state=tk.DISABLED, command=self._toggle_detail_source
        )
        self.detail_source_btn.pack(side=tk.RIGHT, padx=6)
        ttk.Button(actions, text="刷新列表", command=self._refresh_lists).pack(side=tk.RIGHT, padx=6)
        panes.add(top, weight=2)

        detail = ttk.LabelFrame(panes, text="对话详情", padding=8)
        self.detail_meta = tk.StringVar(value="选中一行对话后，这里会显示完整聊天过程。")
        ttk.Label(detail, textvariable=self.detail_meta, wraplength=1000).pack(fill=tk.X, pady=(0, 6))
        self.detail = tk.Text(detail, height=14, wrap=tk.WORD, state=tk.DISABLED)
        scroll = ttk.Scrollbar(detail, orient=tk.VERTICAL, command=self.detail.yview)
        self.detail.configure(yscrollcommand=scroll.set)
        self.detail.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        panes.add(detail, weight=3)

    def _build_history_page(self, page):
        controls = ttk.Frame(page)
        controls.pack(fill=tk.X)
        self.history_prev = ttk.Button(controls, text="上一页", command=lambda: self._load_history_page(self._archive_number - 1))
        self.history_next = ttk.Button(controls, text="下一页", command=lambda: self._load_history_page(self._archive_number + 1))
        self.history_prev.pack(side=tk.LEFT)
        self.history_next.pack(side=tk.LEFT, padx=6)
        ttk.Button(controls, text="返回第一页", command=lambda: self._load_history_page(1)).pack(side=tk.LEFT)
        self.history_page_number = ttk.Label(controls)
        self.history_page_number.pack(side=tk.LEFT, padx=10)
        ttk.Label(controls, text="跳至第").pack(side=tk.LEFT)
        self.history_target = ttk.Entry(controls, width=6)
        self.history_target.pack(side=tk.LEFT, padx=4)
        self.history_target.bind("<Return>", lambda _event: self._jump_history_page())
        ttk.Label(controls, text="页").pack(side=tk.LEFT)
        self.history_go = ttk.Button(controls, text="跳转", command=self._jump_history_page)
        self.history_go.pack(side=tk.LEFT, padx=4)
        panes = ttk.Panedwindow(page, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
        top, bottom = ttk.Frame(panes), ttk.Frame(panes)
        panes.add(top, weight=1)
        panes.add(bottom, weight=2)
        columns = ("last_chat", "source", "chat_type", "closed_at", "parent", "chat_id", "seq")
        self.history_tree = _scrolled_tree(
            top, columns, dict(zip(columns, ("最后聊天时间", "群名 / 单聊对象", "类型", "关闭时间", "所属会话 ID", "对话 ID", "代号"))),
            dict(zip(columns, (150, 165, 80, 150, 170, 175, 50))), height=9, stretch={"source", "chat_id"},
        )
        self.history_tree.bind("<<TreeviewSelect>>", self._on_history_select)
        self.history_body = tk.Text(bottom, wrap=tk.WORD, state=tk.DISABLED)
        scrollbar = ttk.Scrollbar(bottom, orient=tk.VERTICAL, command=self.history_body.yview)
        self.history_body.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.history_body.pack(fill=tk.BOTH, expand=True)
        self._archive_number = 0
        self._archive_pages = 0
        self._archive_revision = None
        self._archive_page_rows = {}

    def _history_text(self, body):
        self.history_body.configure(state=tk.NORMAL)
        self.history_body.delete("1.0", tk.END)
        self.history_body.insert("1.0", body)
        self.history_body.configure(state=tk.DISABLED)

    def _load_history_page(self, number, *, keep_selection=False):
        tree = self.history_tree
        revision = self.store.archive_revision
        page = self.store.history_page(number)
        if not keep_selection:
            tree.delete(*tree.get_children())
            self._archive_page_rows.clear()
            self._history_text("")
        self._archive_revision = revision
        self._archive_number, self._archive_pages = page.number, page.pages
        visible = {}
        for index, row in enumerate(page.rows):
            iid = f"{row['seq']}:{row['chat_id']}"
            if iid in self._archive_page_rows:
                tree.move(iid, "", index)
            else:
                tree.insert("", index, iid=iid, values=(
                    local_time_label(row["last_chat_ms"]), "", conversation_type(row), local_time_label(row["closed_at"]),
                    parent_chat_id(row) or "—", row["chat_id"], row["seq"],
                ))
            visible[iid] = row
        removed = self._archive_page_rows.keys() - visible.keys()
        if removed:
            if removed.intersection(tree.selection()):
                self._history_text("")
            tree.delete(*removed)
        self._archive_page_rows = visible
        self._refresh_history_sources()
        self.history_prev.configure(state=tk.NORMAL if page.number > 1 else tk.DISABLED)
        self.history_next.configure(state=tk.NORMAL if page.number < page.pages else tk.DISABLED)
        state = tk.NORMAL if page.total else tk.DISABLED
        self.history_target.configure(state=tk.NORMAL)
        if not keep_selection or not page.total or not self.history_target.get():
            self.history_target.delete(0, tk.END)
            if page.total:
                self.history_target.insert(0, str(page.number))
        self.history_target.configure(state=state)
        self.history_go.configure(state=state)
        label = f"第 {page.number} 页 / 共 {page.pages} 页 · 共 {page.total} 条" if page.total else "共 0 页 · 0 条"
        self.history_page_number.configure(text=label)

    def _refresh_history_sources(self):
        names = {}
        for iid, row in self._archive_page_rows.items():
            ext_label = str(row.get("external_label") or "")
            key = (row["chat_type"], parent_chat_id(row), ext_label)
            if key not in names:
                names[key] = self._history_source(*key)
            if self.history_tree.set(iid, "source") != names[key]:
                self.history_tree.set(iid, "source", names[key])

    def _jump_history_page(self):
        if not self._archive_pages:
            return
        raw = self.history_target.get().strip()
        try:
            page = int(raw) if raw.isdecimal() else 0
        except ValueError:
            page = 0
        if 1 <= page <= self._archive_pages:
            self._load_history_page(page)
        else:
            messagebox.showinfo("跳转到指定页", f"请输入 1 到 {self._archive_pages} 之间的整数。")
            self.history_target.focus_set()
            self.history_target.selection_range(0, tk.END)

    def _on_history_select(self, _event=None):
        selection = self.history_tree.selection()
        if not selection:
            self._history_text("")
            return
        from bridge.ui.window import _format_local_turns

        row = self._archive_page_rows[selection[0]]
        detail = self.store.history_detail(row["chat_id"], row["seq"])
        self._history_text(_format_local_turns(detail))

    # ------------------------------------------------------------------ 群

    def _build_groups_page(self, page: ttk.Frame) -> None:
        ttk.Label(
            page,
            text="机器人当前所在的群，以及有过对话的单聊。选中一行后在下面改。没单独设置的项跟随「设置」页的默认。",
        ).pack(anchor=tk.W, pady=(0, 6))
        columns = ("name", "group_id", "backend", "model", "workspace", "reply_mode", "topic_count")
        self.group_tree = _scrolled_tree(
            page,
            columns,
            {
                "name": "群名",
                "group_id": "群 ID",
                "backend": "后端",
                "model": "模型",
                "workspace": "默认目录",
                "reply_mode": "回复方式",
                "topic_count": "对话数",
            },
            {"name": 220, "group_id": 200, "backend": 90, "model": 170, "workspace": 260, "reply_mode": 100, "topic_count": 60},
            height=9,
            stretch={"name", "workspace"},
        )
        self.group_tree.bind("<<TreeviewSelect>>", self._on_select_group)

        agent = ttk.LabelFrame(page, text="后端、模型和速度（换后端会新开对话）", padding=8)
        agent.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(agent, text="后端").grid(row=0, column=0, sticky=tk.W)
        self.group_backend_box = ttk.Combobox(
            agent, textvariable=self.group_backend_var, values=["跟随默认", *[BACKEND_LABELS[k] for k in self.config.enabled_backends]], state="readonly", width=12
        )
        self.group_backend_box.grid(row=0, column=1, padx=(6, 16), sticky=tk.W)
        self.group_backend_box.bind("<<ComboboxSelected>>", self._on_group_backend_changed)
        ttk.Label(agent, text="模型").grid(row=0, column=2, sticky=tk.W)
        initial_backend = getattr(self, "_group_form_backend", self.config.default_backend)
        self.group_model_box = ttk.Combobox(
            agent,
            textvariable=self.group_model_var,
            values=["", *self._model_choices(initial_backend, trigger_refresh=False)],
            postcommand=self._fill_group_model_choices,
            width=30,
        )
        self.group_model_box.grid(row=0, column=3, padx=(6, 16), sticky=tk.W)
        ttk.Label(agent, text="思考强度（Codex / Antigravity）").grid(row=0, column=4, sticky=tk.W)
        self.group_effort_box = ttk.Combobox(
            agent,
            textvariable=self.group_effort_var,
            values=["", *self._effort_choices(initial_backend)],
            postcommand=self._fill_group_effort_choices,
            width=10,
        )
        self.group_effort_box.grid(row=0, column=5, padx=(6, 16), sticky=tk.W)
        ttk.Button(agent, text="应用到选中的群", command=self._apply_selected_group_agent).grid(row=0, column=6, sticky=tk.W)
        for column, label, variable, choices in (
            (0, "Cursor Fast", self.group_cursor_fast_var, _GROUP_FAST_LABELS),
            (2, "Codex 速度", self.group_codex_fast_var, _GROUP_CODEX_SPEED_LABELS),
        ):
            ttk.Label(agent, text=label).grid(row=1, column=column, sticky=tk.W, pady=(8, 0))
            ttk.Combobox(agent, textvariable=variable, values=list(choices.values()), state="readonly", width=12).grid(
                row=1, column=column + 1, sticky=tk.W, padx=(6, 16), pady=(8, 0)
            )
        ttk.Label(
            agent,
            text="模型留空使用默认模型。Codex 切换加速档位后，已有对话请用 /newchat 新开。Antigravity 不支持 Fast。",
            foreground="#666",
        ).grid(row=2, column=0, columnspan=7, sticky=tk.W, pady=(6, 0))

        folder = ttk.LabelFrame(page, text="默认目录（只影响这个群以后新开的话题，不改已经在聊的）", padding=8)
        folder.pack(fill=tk.X, pady=(8, 0))
        ttk.Entry(folder, textvariable=self.group_workspace_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(folder, text="浏览", command=lambda: self._browse_into(self.group_workspace_var)).pack(side=tk.LEFT, padx=6)
        ttk.Button(folder, text="应用到选中的群", command=self._bind_selected_group_default).pack(side=tk.LEFT)

        memory = ttk.LabelFrame(
            page, text="记忆（这里每条新对话的第一轮带给模型；退群时清掉。飞书里有权限的人也可以让机器人改）", padding=8
        )
        memory.pack(fill=tk.X, pady=(8, 0))
        self.group_memory = tk.Text(memory, height=4, wrap=tk.WORD)
        self.group_memory.pack(side=tk.LEFT, fill=tk.X, expand=True)
        side = ttk.Frame(memory, padding=(8, 0, 0, 0))
        side.pack(side=tk.LEFT, fill=tk.Y)
        ttk.Button(side, text="保存到选中的群", command=self._save_selected_group_memory).pack(anchor=tk.W)
        ttk.Label(side, textvariable=self.group_memory_meta, foreground="#666", wraplength=170, justify=tk.LEFT).pack(
            anchor=tk.W, pady=(6, 0)
        )

        other = ttk.Frame(page, padding=(0, 8, 0, 0))
        other.pack(fill=tk.X)
        ttk.Label(other, text="回复方式").pack(side=tk.LEFT)
        ttk.Button(other, text="改为话题", command=lambda: self._set_selected_reply_mode("topic")).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(other, text="改为群里回复", command=lambda: self._set_selected_reply_mode("group")).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(other, text="退出选中群", command=self._leave_selected_groups).pack(side=tk.RIGHT)
        ttk.Button(other, text="刷新", command=self._refresh_lists).pack(side=tk.RIGHT, padx=6)

    def _antigravity_models_config(self, *, use_form_proxy: bool = False) -> Any:
        if not use_form_proxy or not hasattr(self, "antigravity_proxy_var"):
            return self.config
        raw_proxy = str(self.antigravity_proxy_var.get() or "").strip()
        try:
            proxy = normalize_proxy_url(raw_proxy) if raw_proxy else ""
        except ValueError:
            proxy = str(getattr(self.config, "antigravity_proxy", "") or "")
        return SimpleNamespace(
            antigravity_bin=str(getattr(self.config, "antigravity_bin", "") or ""),
            antigravity_proxy=proxy,
            antigravity_no_proxy=str(getattr(self.config, "antigravity_no_proxy", "") or ""),
            antigravity_model=str(getattr(self.config, "antigravity_model", "") or ""),
        )

    def _notify_antigravity_models_ready(self, _items: list[dict[str, str]]) -> None:
        events = getattr(self, "events", None)
        if events is not None:
            try:
                events.put(("antigravity_models", None))
            except Exception:
                pass

    def _request_antigravity_models_refresh(self, *, use_form_proxy: bool = False) -> bool:
        if "antigravity" not in self.config.enabled_backends:
            return False
        cfg = self._antigravity_models_config(use_form_proxy=use_form_proxy)
        return refresh_antigravity_models_async(cfg, on_done=self._notify_antigravity_models_ready)

    def _sync_antigravity_model_boxes(self) -> None:
        if getattr(self, "_closing", False):
            return
        agy_box = getattr(self, "antigravity_model_box", None)
        if agy_box is not None:
            try:
                agy_box.configure(
                    values=["", *self._model_choices("antigravity", trigger_refresh=False, use_form_proxy=True)]
                )
            except tk.TclError:
                pass
        group_box = getattr(self, "group_model_box", None)
        if group_box is not None and hasattr(self, "group_backend_var"):
            chosen = _LABEL_TO_BACKEND.get(self.group_backend_var.get(), self.config.default_backend)
            if chosen == "antigravity":
                try:
                    group_box.configure(values=["", *self._model_choices("antigravity", trigger_refresh=False)])
                except tk.TclError:
                    pass

    def _manual_refresh_antigravity_models(self) -> None:
        self._request_antigravity_models_refresh(use_form_proxy=True)
        self._sync_antigravity_model_boxes()

    def _effort_choices(self, backend: str) -> list[str]:
        if backend == "codex":
            return list(CODEX_EFFORT_CHOICES)
        if backend == "antigravity":
            return list(ANTIGRAVITY_EFFORT_CHOICES)
        return []

    def _model_choices(
        self,
        backend: str,
        *,
        trigger_refresh: bool = True,
        use_form_proxy: bool = False,
    ) -> list[str]:
        if backend not in self.config.enabled_backends:
            return []
        if backend == "codex":
            return [item["id"] for item in list_models()]
        if backend == "antigravity":
            cfg = self._antigravity_models_config(use_form_proxy=use_form_proxy)
            items, stale = cached_antigravity_models(cfg)
            if stale and trigger_refresh:
                self._request_antigravity_models_refresh(use_form_proxy=use_form_proxy)
            ids = [item["id"] for item in items]
            configured = str(getattr(self.config, "antigravity_model", "") or "").strip()
            if configured and configured not in ids:
                ids = [configured, *ids]
            return ids
        return [self.config.model_id] if self.config.model_id else []

    def _fill_group_model_choices(self) -> None:
        chosen = _LABEL_TO_BACKEND.get(self.group_backend_var.get(), self.config.default_backend)
        self.group_model_box.configure(values=["", *self._model_choices(chosen)])

    def _fill_group_effort_choices(self) -> None:
        chosen = _LABEL_TO_BACKEND.get(self.group_backend_var.get(), self.config.default_backend)
        effort_box = getattr(self, "group_effort_box", None)
        if effort_box is not None:
            effort_box.configure(values=["", *self._effort_choices(chosen)])

    def _fill_antigravity_model_choices(self) -> None:
        agy_box = getattr(self, "antigravity_model_box", None)
        if agy_box is not None:
            agy_box.configure(values=["", *self._model_choices("antigravity", use_form_proxy=True)])

    def _on_group_backend_changed(self, _event: object = None) -> None:
        backend = _LABEL_TO_BACKEND.get(self.group_backend_var.get(), self.config.default_backend)
        previous = getattr(self, "_group_form_backend", self.config.default_backend)
        if backend != previous:
            self.group_model_var.set("")
            self.group_effort_var.set("")
        self._group_form_backend = backend
        self._fill_group_model_choices()
        self._fill_group_effort_choices()

    def _fill_group_agent(self, group_id: str) -> None:
        binding = self.store.get_chat_agent(group_id, self.config.default_backend)
        self._group_form_backend = binding["backend"] or self.config.default_backend
        self.group_backend_var.set(BACKEND_LABELS.get(binding["backend"], _BACKEND_CHOICES[0]))
        self.group_model_var.set(binding["model"])
        self.group_effort_var.set(binding["effort"])
        self.group_cursor_fast_var.set(_GROUP_FAST_LABELS[binding["cursor_fast"]])
        self.group_codex_fast_var.set(_GROUP_CODEX_SPEED_LABELS[binding["codex_fast"]])
        if hasattr(self, "group_model_box"):
            try:
                self._fill_group_model_choices()
                self._fill_group_effort_choices()
            except tk.TclError:
                pass
        memory = self.store.get_chat_memory(group_id)
        try:
            self.group_memory.delete("1.0", tk.END)
            self.group_memory.insert("1.0", memory["text"])
        except tk.TclError:
            return
        if memory["text"]:
            self.group_memory_meta.set(f"{len(memory['text'])} 字，最后修改 {memory['at'][:16].replace('T', ' ')}")
        else:
            self.group_memory_meta.set("还没有记忆")

    def _save_selected_group_memory(self) -> None:
        from bridge.feishu.turn import CHAT_MEMORY_MAX_CHARS

        items = self._selected_group_ids()
        if len(items) != 1:
            messagebox.showinfo("记忆", "请在上面只选中一个群")
            return
        text = self.group_memory.get("1.0", tk.END).strip()
        if len(text) > CHAT_MEMORY_MAX_CHARS:
            messagebox.showerror("记忆", f"现在 {len(text)} 字，最多 {CHAT_MEMORY_MAX_CHARS} 字。")
            return
        self.store.set_chat_memory(items[0], text, by="窗口")
        self._log(f"群 {items[0]} 的记忆已保存，{len(text)} 字")
        self._fill_group_agent(items[0])

    def _apply_selected_group_agent(self) -> None:
        items = self._selected_group_ids()
        if not items:
            messagebox.showinfo("后端和模型", "请先在上面选中一个群")
            return
        backend = _LABEL_TO_BACKEND.get(self.group_backend_var.get(), "")
        model = self.group_model_var.get().strip()
        effort = self.group_effort_var.get().strip()
        cursor_fast = self.group_cursor_fast_var.get()
        codex_fast = self.group_codex_fast_var.get()
        shown = BACKEND_LABELS.get(backend, "跟随默认")
        if not messagebox.askyesno(
            "后端和模型",
            f"把选中的 {len(items)} 个群改为：\n后端 {shown}\n模型 {model or '跟随默认'}\n思考强度 {effort or '默认'}\n"
            f"Cursor Fast {cursor_fast}\nCodex 速度 {codex_fast}\n\n"
            "如果后端变了，这些群里的对话从下一句起新开，之前的上下文不带过去。",
        ):
            return
        for group_id in items:
            try:
                binding = self.store.get_chat_agent(group_id, self.config.default_backend)
                # 表单里两个空格也可能是另一后端的绑定被隐藏。只保存本后端有变化的格子。
                same_backend = (backend or self.config.default_backend) == (binding["backend"] or self.config.default_backend)
                note = self.bot.bind_chat_agent(
                    group_id,
                    backend=backend,
                    model=None if same_backend and model == binding["model"] else model,
                    effort=None if same_backend and effort == binding["effort"] else effort,
                    cursor_fast=_FAST_VALUE.get(cursor_fast, ""),
                    codex_fast=_CODEX_SPEED_VALUE[codex_fast],
                )
                self._log(f"群 {group_id}：{note}")
            except Exception as exc:
                self._log(f"改后端和模型失败 {group_id}: {exc}")
        self._refresh_sessions()

    # ------------------------------------------------------------------ 用户

    def _build_users_page(self, page: ttk.Frame) -> None:
        ttk.Label(
            page,
            text=(
                "仅已授权用户可以使用。要停用某人，可将「使用机器人」设为单独关。"
                "config.json 的 owner_open_ids 固定是管理员，这里不能改。改完立刻生效，不用重启。"
            ),
            wraplength=1100,
        ).pack(anchor=tk.W, pady=(0, 6))
        body = ttk.Panedwindow(page, orient=tk.HORIZONTAL)
        body.pack(fill=tk.BOTH, expand=True)

        left = ttk.Frame(body)
        self.user_tree = _scrolled_tree(
            left,
            ("name", "open_id", "role", "extra"),
            {"name": "名字", "open_id": "open_id", "role": "角色", "extra": "单独加减"},
            {"name": 90, "open_id": 190, "role": 80, "extra": 110},
            height=14,
            stretch={"extra"},
        )
        self.user_tree.bind("<<TreeviewSelect>>", self._on_select_user)
        denied = ttk.LabelFrame(left, text="最近被挡掉的人（没有「使用机器人」权限，双击填到右边）", padding=6)
        denied.pack(fill=tk.X, pady=(8, 0))
        self.denied_list = tk.Listbox(denied, height=4)
        self.denied_list.pack(fill=tk.X)
        self.denied_list.bind("<Double-Button-1>", self._pick_denied)
        body.add(left, weight=3)

        right = ttk.Frame(body, padding=(10, 0, 0, 0))
        form = ttk.LabelFrame(right, text="用户", padding=8)
        form.pack(fill=tk.X)
        ttk.Label(form, text="open_id").grid(row=0, column=0, sticky=tk.W)
        id_entry = ttk.Entry(form, textvariable=self.user_id_var, width=40)
        id_entry.grid(row=0, column=1, columnspan=3, sticky=tk.W, padx=6)
        id_entry.bind("<FocusOut>", self._resolve_typed_user)
        id_entry.bind("<Return>", self._resolve_typed_user)
        ttk.Label(form, text="名字").grid(row=1, column=0, sticky=tk.W, pady=(6, 0))
        self.user_name_box = ttk.Combobox(form, textvariable=self.user_name_var, width=20)
        self.user_name_box.grid(row=1, column=1, sticky=tk.W, padx=6, pady=(6, 0))
        self.user_name_box.bind("<<ComboboxSelected>>", self._pick_known_name)
        ttk.Label(form, text="角色").grid(row=1, column=2, sticky=tk.W, pady=(6, 0))
        self.user_role_box = ttk.Combobox(form, textvariable=self.user_role_var, state="readonly", width=12)
        self.user_role_box.grid(row=1, column=3, sticky=tk.W, padx=6, pady=(6, 0))
        self.user_role_box.bind("<<ComboboxSelected>>", lambda _e: self._show_role_defaults())
        ttk.Label(form, text="名字可以从机器人见过的人里选，会自动带出 open_id。", foreground="#666").grid(
            row=2, column=0, columnspan=4, sticky=tk.W, pady=(6, 0)
        )

        caps_box = ttk.LabelFrame(right, text="能力项", padding=8)
        caps_box.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        ttk.Label(
            caps_box,
            text="个人开关用「保存用户」。升权会补齐新角色能力并保留额外授权。「角色有」是右下角角色名的默认能力，用「保存角色」。",
            foreground="#666",
            wraplength=640,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 6))
        # 说明比较长，放进可以滚动的区域。
        canvas = tk.Canvas(caps_box, highlightthickness=0, height=300)
        scroll = ttk.Scrollbar(caps_box, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        caps = ttk.Frame(canvas)
        inner = canvas.create_window((0, 0), window=caps, anchor="nw")
        caps.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        note_labels: list[ttk.Label] = []

        def fit_width(event: tk.Event) -> None:
            canvas.itemconfigure(inner, width=event.width)
            for label in note_labels:
                label.configure(wraplength=max(200, event.width - 20))

        canvas.bind("<Configure>", fit_width)

        def wheel(event: tk.Event) -> str:
            canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
            return "break"

        self.user_cap_vars: dict[str, tk.StringVar] = {}
        self.role_cap_vars: dict[str, tk.BooleanVar] = {}
        for index, (cap, name, note, enforcer) in enumerate(CAPABILITIES):
            row = index * 3
            if index:
                ttk.Separator(caps, orient=tk.HORIZONTAL).grid(row=row - 1, column=0, columnspan=3, sticky="ew", pady=4)
            ttk.Label(caps, text=name, font=("", 9, "bold")).grid(row=row, column=0, sticky=tk.W)
            var = tk.StringVar(value=_FOLLOW)
            self.user_cap_vars[cap] = var
            box = ttk.Combobox(caps, textvariable=var, values=[_FOLLOW, _ALLOW, _DENY], state="readonly", width=8)
            box.grid(row=row, column=1, padx=8, sticky=tk.W)
            flag = tk.BooleanVar(value=False)
            self.role_cap_vars[cap] = flag
            ttk.Checkbutton(caps, text="角色有", variable=flag).grid(row=row, column=2, sticky=tk.W)
            label = ttk.Label(caps, text=f"{note}（{enforcer}）", foreground="#666", justify=tk.LEFT)
            label.grid(row=row + 1, column=0, columnspan=3, sticky=tk.W, pady=(2, 0))
            note_labels.append(label)
        caps.columnconfigure(2, weight=1)
        # 滚轮只滚这块区域。不拦的话，鼠标停在下拉框上滚一下就把那一项的设置改掉了。
        for widget in (canvas, caps, *caps.winfo_children()):
            widget.bind("<MouseWheel>", wheel)

        buttons = ttk.Frame(right, padding=(0, 8, 0, 0))
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="保存用户", command=self._save_user).pack(side=tk.LEFT)
        ttk.Button(buttons, text="删除选中用户", command=self._remove_user).pack(side=tk.LEFT, padx=6)
        ttk.Button(buttons, text="新填一个", command=self._clear_user_form).pack(side=tk.LEFT)
        ttk.Button(buttons, text="删除角色", command=self._remove_role).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="保存角色", command=self._save_role).pack(side=tk.RIGHT, padx=6)
        ttk.Entry(buttons, textvariable=self.role_name_var, width=10).pack(side=tk.RIGHT)
        ttk.Label(buttons, text="角色名").pack(side=tk.RIGHT, padx=(0, 4))
        body.add(right, weight=4)
        self._refresh_users()

    def _known_people(self) -> dict[str, str]:
        """按名字选择时只返回唯一匹配的人。"""
        found: dict[str, str] = {}
        clash: set[str] = set()
        for open_id, name in known_display_names().items():
            if name in found and found[name] != open_id:
                clash.add(name)
            found[name] = open_id
        return {name: open_id for name, open_id in found.items() if name not in clash}

    def _refresh_users(self, *, people_only=False) -> None:
        perms = self.bot.perms
        try:
            names = {cap: name for cap, name, _note, _who in CAPABILITIES}
            known = known_display_names()
            users = perms.users()
            for obsolete in set(self.user_tree.get_children()) - users.keys():
                self.user_tree.delete(obsolete)
            ordered = sorted(users.items(), key=lambda pair: (not pair[1]["owner"], pair[1]["role"], pair[0]))
            for index, (open_id, item) in enumerate(ordered):
                extra = [f"+{names[cap]}" for cap in item["allow"]] + [f"-{names[cap]}" for cap in item["deny"]]
                values = (item["name"] or known.get(open_id, ""), open_id,
                          item["role"] + ("（固定）" if item["owner"] else ""), "、".join(extra))
                if self.user_tree.exists(open_id):
                    self.user_tree.item(open_id, values=values)
                    self.user_tree.move(open_id, "", index)
                else:
                    self.user_tree.insert("", index, iid=open_id, values=values)
            roles = list(perms.roles())
            self.user_role_box.configure(values=[role for role in roles if role != ADMIN_ROLE])
            self.user_name_box.configure(values=sorted(self._known_people()))
            self.denied_list.delete(0, tk.END)
            for open_id, info in reversed(list(self.bot.denied_senders.items())):
                self.denied_list.insert(tk.END, f"{open_id}    {info.get('at', '')}    {known.get(open_id, '')}")
        except tk.TclError:
            return
        key = self._editing_user_id
        if key and key in users and self.user_id_var.get().strip() == key:
            self._fill_user_form(key, users[key], known.get(key, ""), refresh=True)
        elif not people_only and not self._role_form_edited():
            self._show_role_defaults()

    def _role_form_state(self) -> tuple:
        return self.role_name_var.get(), tuple(flag.get() for flag in self.role_cap_vars.values())

    def _role_form_edited(self) -> bool:
        return self._role_baseline is not None and self._role_form_state() != self._role_baseline

    def _show_role_defaults(self) -> None:
        role = self.user_role_var.get()
        if role:
            self.role_name_var.set(role)
        caps = set(self.bot.perms.roles().get(role, []))
        for cap, flag in self.role_cap_vars.items():
            flag.set(cap in caps)
        self._role_baseline = self._role_form_state()

    def _on_select_user(self, _event: object = None) -> None:
        items = list(self.user_tree.selection())
        if not items:
            return
        open_id = str(items[0])
        item = self.bot.perms.users().get(open_id)
        if item is None:
            return
        self._fill_user_form(open_id, item, str(self.user_tree.set(open_id, "name")))

    def _fill_user_form(self, open_id: str, item: dict, display_name: str, *, refresh=False) -> None:
        variables = {"name": self.user_name_var, "role": self.user_role_var, **self.user_cap_vars}
        values = {"name": item["name"] or display_name, "role": item["role"]}
        for cap in self.user_cap_vars:
            values[cap] = _DENY if cap in item["deny"] else _ALLOW if cap in item["allow"] else _FOLLOW
        if refresh:
            previous = self._loaded_user_fields
            # 同一项在两端改成了不同值，留住草稿。保存时用原名单快照检测冲突。
            if any(var.get() not in (previous[key], values[key]) and values[key] != previous[key]
                   for key, var in variables.items()):
                return
        self.user_id_var.set(open_id)
        for key, var in variables.items():
            if not refresh or var.get() == previous[key]:
                var.set(values[key])
        if self._editing_user_id != open_id or not self._role_form_edited():
            self._show_role_defaults()
        self._editing_user_id = open_id
        self._loaded_user_fields = values
        self._loaded_user_record = {key: item[key] for key in ("name", "role", "allow", "deny")}

    def _pick_denied(self, _event: object = None) -> None:
        picked = self.denied_list.curselection()
        if not picked:
            return
        open_id = str(self.denied_list.get(picked[0])).split()[0]
        self._pick_user_id(open_id, known_display_names().get(open_id, ""))

    def _pick_known_name(self, _event: object = None) -> None:
        name = self.user_name_var.get().strip()
        open_id = self._known_people().get(name)
        if open_id:
            self._pick_user_id(open_id, name)

    def _resolve_typed_user(self, _event: object = None) -> None:
        key = self.user_id_var.get().strip()
        if key.startswith("ou_") and key != self._editing_user_id:
            # 新建表单允许先填名字和角色、最后输入 ID；已登记的身份则加载本人设置。
            if self._editing_user_id or self.user_tree.exists(key):
                self._pick_user_id(key, known_display_names().get(key, ""))

    def _pick_user_id(self, open_id: str, name: str) -> None:
        item = self.bot.perms.users().get(open_id)
        if item is not None:
            if self.user_tree.exists(open_id):
                self.user_tree.selection_set(open_id)
            self._fill_user_form(open_id, item, name)
        else:
            self._clear_user_form()
            self.user_id_var.set(open_id)
            self.user_name_var.set(name)

    def _clear_user_form(self) -> None:
        self._editing_user_id = ""
        self.user_id_var.set("")
        self.user_name_var.set("")
        self.user_role_var.set(DEFAULT_ROLE)
        self._show_role_defaults()
        for var in self.user_cap_vars.values():
            var.set(_FOLLOW)
        try:
            self.user_tree.selection_remove(*self.user_tree.selection())
        except tk.TclError:
            pass

    def _save_user(self) -> None:
        open_id = self.user_id_var.get().strip()
        role = self.user_role_var.get().strip()
        if self.bot.perms.is_owner(open_id):
            messagebox.showinfo("用户", "这个人在 config.json 的 owner_open_ids 里，固定是管理员，不用在这里登记。")
            return
        try:
            self.bot.perms.set_user(
                open_id,
                name=self.user_name_var.get().strip(),
                role=role,
                allow=[cap for cap, var in self.user_cap_vars.items() if var.get() == _ALLOW],
                deny=[cap for cap, var in self.user_cap_vars.items() if var.get() == _DENY],
                expected=self._loaded_user_record if self._editing_user_id == open_id and open_id else {},
            )
        except (ValueError, OSError) as exc:
            messagebox.showerror("用户", str(exc))
            return
        self.bot.denied_senders.pop(open_id, None)
        self._log(f"已保存用户 {open_id} 角色={role}")
        self._fill_user_form(open_id, self.bot.perms.users()[open_id], self.user_name_var.get())
        self._refresh_users()

    def _remove_user(self) -> None:
        items = [str(item) for item in self.user_tree.selection()]
        if not items:
            messagebox.showinfo("用户", "请先在左边选中一个用户")
            return
        fixed = [item for item in items if self.bot.perms.is_owner(item)]
        if fixed:
            messagebox.showinfo("用户", "owner_open_ids 里的人要在 config.json 里改，这里删不了。")
            return
        if not messagebox.askyesno(
            "用户",
            f"删除选中的 {len(items)} 个用户？\n"
            f"移除后该用户将失去使用权限。\n"
            "若要保留角色设置，也可以取消此操作并单独关闭「使用机器人」。",
        ):
            return
        for open_id in items:
            self.bot.perms.remove_user(open_id)
            self._log(f"已删除用户 {open_id}")
        self._clear_user_form()
        self._refresh_users()

    def _save_role(self) -> None:
        name = self.role_name_var.get().strip()
        try:
            self.bot.perms.set_role(name, [cap for cap, flag in self.role_cap_vars.items() if flag.get()])
        except ValueError as exc:
            messagebox.showerror("角色", str(exc))
            return
        self._log(f"已保存角色 {name}")
        if self._role_baseline is None or self.user_role_var.get() == self._role_baseline[0]:
            self.user_role_var.set(name)
        self._show_role_defaults()
        self._refresh_users()

    def _remove_role(self) -> None:
        name = self.role_name_var.get().strip()
        if not name or not messagebox.askyesno("角色", f"删除角色「{name}」？"):
            return
        try:
            self.bot.perms.remove_role(name)
        except ValueError as exc:
            messagebox.showerror("角色", str(exc))
            return
        self._log(f"已删除角色 {name}")
        self.user_role_var.set("")
        self.role_name_var.set("")
        self._show_role_defaults()
        self._refresh_users()

    # ------------------------------------------------------------------ 设置

    def _build_settings_page(self, page: ttk.Frame) -> None:
        box = ttk.LabelFrame(page, text="默认设置", padding=10)
        box.pack(fill=tk.X)
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="默认工作区").grid(row=0, column=0, sticky=tk.W)
        ttk.Entry(box, textvariable=self.workspace_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(box, text="浏览", command=self._browse_workspace).grid(row=0, column=2)
        ttk.Label(box, text="默认后端").grid(row=1, column=0, sticky=tk.W, pady=(8, 0))
        ttk.Combobox(
            box,
            textvariable=self.backend_var,
            values=[BACKEND_LABELS[item] for item in self.config.enabled_backends],
            state="readonly",
            width=12,
        ).grid(row=1, column=1, sticky=tk.W, padx=6, pady=(8, 0))
        ttk.Label(box, text="Cursor 模型").grid(row=2, column=0, sticky=tk.W, pady=(8, 0))
        cursor_row = ttk.Frame(box)
        cursor_row.grid(row=2, column=1, sticky=tk.W, padx=6, pady=(8, 0))
        ttk.Entry(cursor_row, textvariable=self.model_var, width=32).pack(side=tk.LEFT)
        ttk.Label(cursor_row, text="Cursor Fast").pack(side=tk.LEFT, padx=(12, 4))
        ttk.Combobox(
            cursor_row, textvariable=self.cursor_fast_var, values=list(_CURSOR_FAST_LABELS.values()), state="readonly", width=14
        ).pack(side=tk.LEFT)
        ttk.Label(box, text="Codex 模型").grid(row=3, column=0, sticky=tk.W, pady=(8, 0))
        row = ttk.Frame(box)
        row.grid(row=3, column=1, sticky=tk.W, padx=6, pady=(8, 0))
        self.codex_model_box = ttk.Combobox(
            row, textvariable=self.codex_model_var, values=["", *self._model_choices("codex")], width=30
        )
        self.codex_model_box.configure(
            postcommand=lambda: self.codex_model_box.configure(values=["", *self._model_choices("codex")])
        )
        self.codex_model_box.pack(side=tk.LEFT)
        ttk.Label(row, text="思考强度").pack(side=tk.LEFT, padx=(12, 4))
        self.codex_effort_box = ttk.Combobox(
            row, textvariable=self.codex_effort_var, values=["", *CODEX_EFFORT_CHOICES], width=10
        )
        self.codex_effort_box.pack(side=tk.LEFT)
        ttk.Label(row, text="速度").pack(side=tk.LEFT, padx=(12, 4))
        ttk.Combobox(
            row, textvariable=self.codex_fast_var, values=list(_CODEX_SPEED_LABELS.values()), state="readonly", width=12
        ).pack(side=tk.LEFT)
        ttk.Label(box, text="Antigravity 模型").grid(row=4, column=0, sticky=tk.W, pady=(8, 0))
        agy_row = ttk.Frame(box)
        agy_row.grid(row=4, column=1, sticky=tk.W, padx=6, pady=(8, 0))
        self.antigravity_model_box = ttk.Combobox(
            agy_row,
            textvariable=self.antigravity_model_var,
            values=["", *self._model_choices("antigravity", trigger_refresh=False, use_form_proxy=True)],
            postcommand=self._fill_antigravity_model_choices,
            width=30,
        )
        self.antigravity_model_box.pack(side=tk.LEFT)
        ttk.Button(agy_row, text="刷新", width=5, command=self._manual_refresh_antigravity_models).pack(
            side=tk.LEFT, padx=(4, 0)
        )
        ttk.Label(agy_row, text="思考强度").pack(side=tk.LEFT, padx=(10, 4))
        self.antigravity_effort_box = ttk.Combobox(
            agy_row, textvariable=self.antigravity_effort_var, values=["", *ANTIGRAVITY_EFFORT_CHOICES], width=10
        )
        self.antigravity_effort_box.pack(side=tk.LEFT)
        ttk.Label(agy_row, text="VPS 代理").pack(side=tk.LEFT, padx=(10, 4))
        self.antigravity_proxy_show_var = tk.BooleanVar(value=False)
        self.antigravity_proxy_entry = ttk.Entry(agy_row, textvariable=self.antigravity_proxy_var, width=24, show="*")
        self.antigravity_proxy_entry.pack(side=tk.LEFT)
        ttk.Checkbutton(
            agy_row,
            text="显示",
            variable=self.antigravity_proxy_show_var,
            command=self._toggle_proxy_visibility,
        ).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Label(
            box,
            text=(
                "Codex / Antigravity 模型和思考强度可以留空。VPS 代理默认遮蔽显示，仅作用于 Antigravity 子进程（如 http://host:port），留空直连。"
                "Fast / Ultrafast 仅支持 Cursor / Codex，并消耗更多额度。"
            ),
            foreground="#666",
            wraplength=960,
            justify=tk.LEFT,
        ).grid(row=5, column=1, sticky=tk.W, padx=6, pady=(8, 0))
        ttk.Button(box, text="应用设置", command=self._apply_settings).grid(row=6, column=1, sticky=tk.W, padx=6, pady=(12, 0))

        info = ttk.LabelFrame(page, text="本机情况", padding=10)
        info.pack(fill=tk.X, pady=(10, 0))
        self.settings_info_var = tk.StringVar(value="")
        self._refresh_settings_info()
        ttk.Label(info, textvariable=self.settings_info_var, justify=tk.LEFT).pack(anchor=tk.W)

    def _toggle_proxy_visibility(self) -> None:
        show = "" if self.antigravity_proxy_show_var.get() else "*"
        self.antigravity_proxy_entry.configure(show=show)

    def _refresh_settings_info(self) -> None:
        codex = find_codex(self.config.codex_bin)
        agy = find_antigravity(self.config.antigravity_bin)
        lines = [
            f"Codex 命令行：{codex or '没有找到。装 Codex 桌面版，或把路径写进 config.json 的 codex_bin'}",
            f"Antigravity 命令行：{agy or '没有找到。安装 agy，或把路径写进 config.json 的 antigravity_bin'}",
            f"Antigravity 代理：{mask_proxy_url(self.config.antigravity_proxy) or '未配置（直连）'}",
            f"Cursor API Key：{'已配置' if self.config.cursor_api_key else '未配置'}",
            f"飞书应用：{self.config.app_id or '未配置'}",
            f"指定人员（固定管理员）：{len(self.config.owner_open_ids)} 人",
            "启用后端和群聊白名单在 config.json 里改，改完要重启。",
        ]
        if hasattr(self, "settings_info_var"):
            self.settings_info_var.set("\n".join(lines))

    def _read_settings_form(self) -> dict[str, Any] | None:
        """读设置页填的内容。有问题就弹框说明并返回 None。"""
        workspace = Path(self.workspace_var.get().strip())
        model_id = self.model_var.get().strip()
        from bridge.config import allowed_workspace_location
        if not workspace.is_dir() or not allowed_workspace_location(workspace):
            messagebox.showerror("设置无效", "请选择独立的工作区目录，不能包含机器人目录。")
            return None
        if "cursor" in self.config.enabled_backends and not model_id:
            messagebox.showerror("设置无效", "Cursor 模型不能为空")
            return None
        agy_effort = self.antigravity_effort_var.get().strip().lower()
        if agy_effort and agy_effort not in ANTIGRAVITY_EFFORTS:
            messagebox.showerror("设置无效", "Antigravity 思考强度须留空，或填 low、medium、high、xhigh、max")
            return None
        try:
            agy_proxy = normalize_proxy_url(self.antigravity_proxy_var.get())
        except ValueError as exc:
            messagebox.showerror("设置无效", f"Antigravity 代理无效:\n{exc}")
            return None
        return {
            "workspace": workspace,
            "model_id": model_id,
            "default_backend": normalize_backend(_LABEL_TO_BACKEND.get(self.backend_var.get(), "cursor")),
            "codex_model": self.codex_model_var.get().strip(),
            "codex_effort": self.codex_effort_var.get().strip().lower(),
            "codex_fast": codex_fast_setting(_CODEX_SPEED_VALUE[self.codex_fast_var.get()]),
            "cursor_fast": _FAST_VALUE.get(self.cursor_fast_var.get(), ""),
            "antigravity_model": self.antigravity_model_var.get().strip(),
            "antigravity_effort": agy_effort,
            "antigravity_proxy": agy_proxy,
        }

    # ------------------------------------------------------------------ 日志

    def _build_log_page(self, page: ttk.Frame) -> None:
        self.log = tk.Text(page, wrap=tk.WORD, state=tk.DISABLED)
        scroll = ttk.Scrollbar(page, orient=tk.VERTICAL, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
