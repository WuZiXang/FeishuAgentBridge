from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from bridge.agent_cleanup import drain
from bridge.config import (
    BACKEND_LABELS,
    backend_label,
    backend_of_agent,
    normalize_backend,
    resolve_workspace_target,
    workspace_label,
    workspace_status_text,
    workspace_switch_request,
    workspace_unknown_text,
)
from bridge.feishu.rules import (
    _now_ms,
    help_text,
    message_create_ms,
    reply_mode_label,
    stopped_followup,
)

STOP_CARD_TEXT = stopped_followup("p2p")
GROUP_STOP_CARD_TEXT = stopped_followup("group")


class CommandsMixin:
    def _request_stop(self, chat_id: str, *, wait: bool = True) -> bool:
        gate = self._current_gate(chat_id)
        waiting = bool(gate and gate.pending())
        running = self.runtime.is_running(chat_id)
        if gate:
            gate.cancel()
        if wait:
            cancelled = self.runtime.request_cancel(chat_id)
        else:
            cancelled = self.runtime.request_cancel(chat_id, wait=False)
        active = bool(running or waiting or cancelled)
        if active:
            self._silence_progress(chat_id)
        return active

    def _stop_card_text(self, chat_id: str) -> str:
        session = self.store.get(chat_id) or {}
        chat_type = str(session.get("chat_type") or "")
        if chat_type == "group" or (chat_type != "p2p" and self.group_reply_mode(chat_id) == "group"):
            return GROUP_STOP_CARD_TEXT
        return STOP_CARD_TEXT

    def _stop_current(self, data: Any, chat_id: str) -> None:
        in_group = str(getattr(data.event.message, "chat_type", "") or "") == "group"
        if self._request_stop(chat_id):
            self._mark_status(
                chat_id,
                self._stop_card_text(chat_id),
                running=False,
                template="grey",
                subtitle="已停止",
            )
            if in_group:
                self._reply(data, "正在停止当前这一轮。对话还在，之后 @ 我会接着处理。")
            else:
                self._reply(data, "正在停止当前这一轮。对话还在，之后直接留言会接着处理。")
            return
        if in_group:
            self._reply(data, "当前没有进行中的这一轮。@ 我就会在这个对话里继续。")
        else:
            self._reply(data, "当前没有进行中的这一轮。直接留言就会在这个对话里继续。")

    def _stop_all(self, data: Any, chat_id: str) -> None:
        """停掉正在跑的这一轮，并丢掉这条对话里还排着、还没开始的。对话不重置。

        不能动 _gen：那是开新对话用的，变了之后正在跑的那一轮收尾时会把对话删掉、结果也不记。
        """
        with self._lane_lock:
            self._halt[chat_id] = self._halt.get(chat_id, 0) + 1
            queued = self._queues.get(chat_id)
            dropped = len(queued) if queued else 0
            if queued:
                queued.clear()
            # 已经取出、还在准备的那一轮不在队列里，也还没进运行。它会在交给模型之前自己放下。
            preparing = chat_id in self._lane_alive
        running = self._request_stop(chat_id)
        stopped = running or preparing
        in_group = str(getattr(data.event.message, "chat_type", "") or "") == "group"
        # 只有真的停了一轮才改进度卡片。还在准备的那一轮没有自己的卡片，这时改到的会是上一轮的结果。
        if running:
            self._mark_status(
                chat_id,
                self._stop_card_text(chat_id),
                running=False,
                template="grey",
                subtitle="已停止",
            )
        if in_group:
            later = "对话还在，之后 @ 我会接着处理。"
            idle = "当前没有进行中的这一轮，也没有排着要执行的。@ 我就会在这个对话里继续。"
        else:
            later = "对话还在，之后直接留言会接着处理。"
            idle = "当前没有进行中的这一轮，也没有排着要执行的。直接留言就会在这个对话里继续。"
        if stopped and dropped:
            head = f"正在停止当前这一轮，后面 {dropped} 条不再执行。"
        elif stopped:
            head = "正在停止当前这一轮，没有还排着的。"
        elif dropped:
            head = f"当前这一轮已经不在跑。后面 {dropped} 条不再执行。"
        else:
            self._reply(data, idle)
            return
        self._reply(data, head + later)

    def _begin_new_chat(self, data: Any) -> None:
        message = data.event.message
        chat_id = self._session_id(data)
        seq = getattr(data, "_new_chat_expected_seq", None)
        if seq is None:
            seq = self.store.current_seq(chat_id)
        with self._lane_lock:
            if self.store.current_seq(chat_id) != seq:
                self._restore_new_chat_cutoff(data)
                return
            self._reset_chat(
                chat_id, expected_seq=seq, keep_thread=True,
                accept_after_ms=message_create_ms(message, getattr(data, "_raw_event", None)) or _now_ms(),
            )
            self._gen[chat_id] = self._gen.get(chat_id, 0) + 1
            queued = self._queues.get(chat_id)
            if queued:
                queued.clear()
        gate = self._current_gate(chat_id)
        if gate:
            gate.cancel()
        self.runtime.request_cancel(chat_id)
        self._drain_agent_cleanup()
        self._reply(data, self._new_chat_reply(data))

    def _handle_command(
        self,
        data: Any,
        chat_id: str,
        name: str,
        arg: str,
        _parsed: Any,
    ) -> bool:
        """认得出的指令立刻回复。认不出时返回 False，交给队列。"""
        session = self.store.get(chat_id) or {}
        if name == "help":
            self._reply(data, help_text())
            return True
        if name == "status":
            gate = self._current_gate(chat_id)
            with self._lane_lock:
                pending_count = len(self._queues.get(chat_id) or [])
            backend, model = self._agent_summary(session, str(getattr(data.event.message, "chat_id", "") or ""))
            workspace = self._workspace_for(
                session, chat_type=data.event.message.chat_type, feishu_chat_id=data.event.message.chat_id
            )
            reply_line = ""
            message = data.event.message
            if str(getattr(message, "chat_type", "") or "") not in {"", "p2p"}:
                reply_line = (
                    f"回复：{reply_mode_label(self._message_reply_mode(message))}\n"
                )
            self._reply(
                data,
                f"{reply_line}"
                f"后端：{BACKEND_LABELS[backend]}\n"
                f"模型：{model}\n"
                f"工作区：{workspace_label(workspace)}（{workspace}）\n"
                f"进行中：{'是' if self.runtime.is_running(chat_id) else '否'}\n"
                f"等待选择：{'是' if gate and gate.pending() else '否'}\n"
                f"排队留言：{pending_count}",
            )
            return True
        if name == "model":
            feishu_chat = str(getattr(data.event.message, "chat_id", "") or "")
            if not arg:
                backend, current = self._agent_summary(session, feishu_chat)
                self._reply(
                    data,
                    f"当前后端：{BACKEND_LABELS[backend]}，模型：{current}\n"
                    "发送 /模型 模型名 只改这条对话，/模型 默认 恢复这个群的设置。/模型列表 看这个后端有哪些模型。",
                )
                return True
            if arg.lower() in {"默认", "清除", "reset", "default"}:
                self.store.upsert(chat_id, clear_model_override=True)
                _backend, current = self._agent_summary(self.store.get(chat_id) or {}, feishu_chat)
                self._reply(data, f"已恢复这个群的模型 {current}。下一条留言生效。")
                return True
            backend, _ = self._agent_summary(session, feishu_chat)
            self.store.upsert(chat_id, model_override=arg, model_backend=backend, feishu_chat_id=feishu_chat)
            self._reply(data, f"这个对话接下来使用 {arg}。")
            return True
        if name == "models":
            backend, _model = self._agent_summary(session, str(getattr(data.event.message, "chat_id", "") or ""))
            if backend not in self.config.enabled_backends:
                self._reply(data, "当前会话绑定的后端已停用，请管理员重新绑定。")
                return True
            try:
                lines = self.runtime.list_model_lines(backend)
            except Exception as exc:
                self._reply(data, f"读取模型列表失败: {exc}")
                return True
            shown = lines[:40]
            extra = f"\n…还有 {len(lines) - len(shown)} 个" if len(lines) > len(shown) else ""
            self._reply(
                data,
                f"{BACKEND_LABELS[backend]} 可用模型：\n" + ("\n".join(shown) if shown else "（空）") + extra,
            )
            return True
        if name in {"usage", "reload"}:
            if resolve_workspace_target(str(self._workspace_for(session))) is None:
                self._reply(data, "当前工作区已停用，请管理员重新绑定。")
                return True
        if name == "usage":
            if self.runtime.is_running(chat_id):
                self._reply(data, "这一轮还在跑，结束后再发 /用量。")
                return True
            agent_id = str(session.get("agent_id") or "")
            try:
                self._reply(
                    data,
                    self.runtime.usage_text(agent_id, workspace=self._workspace_for(session)),
                )
            except Exception as exc:
                self._reply(data, f"读取用量失败: {exc}")
            return True
        if name == "reload":
            if self.runtime.is_running(chat_id):
                self._reply(data, "这一轮还在跑，结束后再 /重载。")
                return True
            agent_id = str(session.get("agent_id") or "")
            try:
                self.runtime.reload_agent(agent_id, self._workspace_for(session))
            except Exception as exc:
                self._reply(data, f"重载失败: {exc}")
                return True
            if str(getattr(data.event.message, "chat_type", "") or "") == "group":
                self._reply(data, "已重新读取规则、技能和 MCP。下一次 @ 我会用新配置。")
            else:
                self._reply(data, "已重新读取规则、技能和 MCP。下一条留言会用新配置。")
            return True
        return False

    @staticmethod
    def _session_model(session: dict[str, Any] | None, backend: str) -> str:
        session = session or {}
        owner = session.get("model_backend")
        if not owner and session.get("agent_id"):
            owner = backend_of_agent(session["agent_id"])
        return str(session.get("model_override") or "").strip() if not owner or owner == backend else ""

    def _agent_summary(self, session: dict[str, Any] | None, feishu_chat_id: str) -> tuple[str, str]:
        """这条对话下一轮会用的后端和模型。和 turn.py 里定这一轮用什么的规则一致。"""
        binding = self.store.get_chat_agent(feishu_chat_id, self.config.default_backend)
        backend = normalize_backend(binding["backend"] or self.config.default_backend)
        model = self._session_model(session, backend) or binding["model"]
        if backend == "codex":
            model = model or self.config.codex_model or "Codex 默认"
        elif backend == "antigravity":
            model = model or self.config.antigravity_model or "Antigravity 默认"
        else:
            model = model or self.config.model_id
        return backend, model

    def bind_chat_agent(
        self,
        feishu_chat_id: str,
        *,
        backend: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        fast: str | None = None,
        cursor_fast: str | None = None,
        codex_fast: str | None = None,
    ) -> str:
        """改一个群或单聊的后端、模型、思考强度和 Fast。None 不动，空串清掉。"""
        key = (feishu_chat_id or "").strip()
        if not key:
            raise RuntimeError("没有会话号")
        if backend is not None and backend.strip() and backend.strip().lower() not in self.config.enabled_backends:
            raise RuntimeError(f"可用后端为 {'、'.join(self.config.enabled_backends)}")
        default_backend = self.config.default_backend
        before, after = self.store.set_chat_agent(
            key,
            backend=None if backend is None else backend.strip().lower(),
            model=model,
            effort=effort,
            default_backend=default_backend,
            fast=fast,
            cursor_fast=cursor_fast,
            codex_fast=codex_fast,
        )
        self._notify_sessions()
        shown_backend = normalize_backend(after["backend"] or default_backend)
        if shown_backend == "codex":
            shown_model = after["model"] or self.config.codex_model or "Codex 默认"
        elif shown_backend == "antigravity":
            shown_model = after["model"] or self.config.antigravity_model or "Antigravity 默认"
        else:
            shown_model = after["model"] or self.config.model_id
        self._emit(f"会话 {key} 绑定改为 后端={shown_backend} 模型={shown_model} 强度={after['effort'] or '默认'}")
        switched = normalize_backend(before["backend"] or default_backend) != shown_backend
        tail = (
            "后端换了，这里的对话从下一句起新开，之前的上下文不带过去。"
            if switched
            else "下一句起生效。已经用 /模型 单独改过的对话仍用它自己的模型。"
        )
        effort_text = (
            f"，思考强度 {after['effort']}"
            if after["effort"] and shown_backend in {"codex", "antigravity"}
            else ""
        )
        speed_labels = {"true": "开启", "false": "关闭", "": "跟随全局"}
        only_speed = backend is None and model is None and effort is None
        requested = {"cursor": cursor_fast, "codex": codex_fast}
        if fast is not None and shown_backend in requested:
            requested[shown_backend] = fast
        notes = []
        for name, value in requested.items():
            field = f"{name}_fast"
            if value is None or (before[field] == after[field] and not only_speed):
                continue
            if after[field] == "ultrafast":
                notes.append(f"{BACKEND_LABELS[name]} 速度已设为 Ultrafast。")
            else:
                notes.append(f"{BACKEND_LABELS[name]} Fast 已设为{speed_labels[after[field]]}。")
            if name == shown_backend == "codex" and not switched:
                enabled = after[field] in {"true", "ultrafast"} if after[field] else self.config.codex_fast
                if enabled:
                    notes.append("已有的 Codex 对话需要发 /newchat 开新对话才会请求所选的 Fast / Ultrafast 档位。")
        if notes and only_speed:
            return "".join(notes)
        return f"这里以后用 {BACKEND_LABELS[shown_backend]}，模型 {shown_model}{effort_text}。{tail}{''.join(notes)}"

    def _agent_register_user(self, actor_open_id: str, open_id: str, role: str, name: str) -> str:
        """模型按这一轮发送者的要求登记别人。能不能登记、能登记成什么都由 Permissions 判断。"""
        shown = (name or "").strip()
        if not shown:
            # 没给名字就用桥从消息 @ 里记下的显示名，窗口里好认。
            try:
                from bridge.feishu import mentions

                shown = str((mentions._load(mentions.library_path()).get(open_id) or {}).get("name") or "")
            except Exception:
                shown = ""
        note = self.perms.register_by(actor_open_id, open_id, role, shown)
        self.denied_senders.pop(open_id, None)
        self._emit(f"{actor_open_id} 登记用户 {open_id} 角色={role}：{note}")
        self._on_people_changed()
        return note

    def _new_chat_reply(self, data: Any | None = None) -> str:
        default = Path(self.config.workspace)
        if data is not None:
            message = getattr(getattr(data, "event", None), "message", None)
            chat_type = str(getattr(message, "chat_type", "") or "")
            if chat_type and chat_type != "p2p":
                feishu_chat = str(getattr(message, "chat_id", "") or "")
                default = self._group_default_path(feishu_chat)
                if self.group_reply_mode(feishu_chat) == "group":
                    return (
                        "已开新对话，之前的上下文不再带上。"
                        f"这个群是群里直接回复，工作目录：{workspace_label(default)}（{default}）。"
                        "请 @ 我发送下一条。只有 @ 我才会回复，回复出现在群里。"
                    )
                return (
                    "已开新对话，之前的上下文不再带上。"
                    f"接下来这条话题使用：{workspace_label(default)}（{default}）。"
                    "请 @ 我发送下一条。话题里也要 @ 才会回复。"
                )
        return (
            "已开新对话，之前的上下文不再带上。"
            f"接下来这条话题使用：{workspace_label(default)}（{default}）。"
            "请发送下一条消息开始。"
        )

    def _group_default_path(self, feishu_chat_id: str) -> Path:
        raw = self.store.get_group_default(feishu_chat_id)
        if raw:
            path = Path(raw)
            if resolve_workspace_target(str(path)) is not None and path.is_dir():
                return path
        return Path(self.config.workspace)

    def _workspace_for(
        self,
        session: dict[str, Any] | None,
        *,
        chat_type: str = "",
        feishu_chat_id: str = "",
    ) -> Path:
        raw = str((session or {}).get("workspace") or "").strip()
        if raw:
            return Path(raw)
        if chat_type and chat_type != "p2p":
            return self._group_default_path(feishu_chat_id)
        return Path(self.config.workspace)

    def _handle_workspace_command(self, data: Any, chat_id: str, arg: str) -> None:
        session = self.store.get(chat_id) or {}
        message = data.event.message
        if not (arg or "").strip():
            current = self._workspace_for(
                session,
                chat_type=str(getattr(message, "chat_type", "") or ""),
                feishu_chat_id=str(getattr(message, "chat_id", "") or ""),
            )
            self._reply(
                data,
                workspace_status_text(
                    current,
                    self.config.workspace,
                    bound=bool(str(session.get("workspace") or "").strip()),
                ),
            )
            return
        target = resolve_workspace_target(arg)
        if target is None:
            self._reply(data, workspace_unknown_text(arg))
            return
        chat_type = str(getattr(data.event.message, "chat_type", "") or "")
        try:
            note = self.rebind_workspace(chat_id, target, chat_type=chat_type or None)
        except Exception as exc:
            self._reply(data, str(exc))
            return
        self._reply(data, note)

    def rebind_workspace(
        self,
        chat_id: str,
        workspace: Path,
        *,
        chat_type: str | None = None,
    ) -> str:
        """只改这一个飞书对话的工作区。旧 Cursor 对话关掉，下一条在新目录重开。"""
        target = resolve_workspace_target(str(workspace))
        if target is None:
            raise RuntimeError("只能绑定管理员已配置且仍存在的工作区。")
        with self._lane_lock:
            queued = bool(self._queues.get(chat_id))
        if queued or self.runtime.is_running(chat_id):
            raise RuntimeError("这个对话还有留言在处理，结束后再重新绑定工作区。")
        with self._chat_lock(chat_id):
            session = self.store.get(chat_id) or {}
            current_raw = str(session.get("workspace") or "").strip()
            same = False
            if current_raw:
                try:
                    same = Path(current_raw).resolve() == target
                except OSError:
                    same = False
            agent_id = str(session.get("agent_id") or "").strip()
            if same:
                return f"这个对话已经绑定在{workspace_label(target)}：{target}"
            self.store.rebind(chat_id, agent_id, chat_type=chat_type, workspace=str(target), status="idle")
            self._drain_agent_cleanup()
            self._notify_sessions()
        self._emit(f"对话 {chat_id} 工作区改为 {target}")
        feishu_chat_id = str(session.get("feishu_chat_id") or "").strip()
        if str(session.get("chat_type") or "") == "external":
            ext_backend = (
                backend_of_agent(agent_id)
                if agent_id
                else normalize_backend(session.get("backend"))
            )
            engine = backend_label(ext_backend)
        else:
            engine = backend_label(
                self.store.get_chat_agent(feishu_chat_id)["backend"] or self.config.default_backend
            )
        if (chat_type or "") != "p2p" and feishu_chat_id:
            group_default = self._group_default_path(feishu_chat_id)
            tail = (
                f"本群以后新开的话题仍使用：{workspace_label(group_default)}（{group_default}）。"
            )
        else:
            default = Path(self.config.workspace)
            tail = f"新开的对话仍使用默认工作区：{workspace_label(default)}（{default}）。"
            if (chat_type or "") == "p2p" and (not feishu_chat_id or chat_id == feishu_chat_id):
                # 单聊主对话：之后新开的话题会抄走主对话绑定的目录，见 _carry_p2p_topic_session。
                tail = (
                    f"这条单聊里之后新开的话题沿用这个工作区。"
                    f"发 {self.config.new_chat_command} 重开主对话后回到默认工作区：{workspace_label(default)}（{default}）。"
                )
        return (
            f"已把这个话题绑定到{workspace_label(target)}：{target}\n"
            f"下一条留言会在这个工作区新开 {engine} 对话。其它话题不变。\n"
            + tail
        )

    def _agent_bind_workspace(self, chat_id: str, target: str) -> str:
        """模型请求换目录。目录不存在则失败，且不改当前绑定。真正换绑在本轮结束后提交。"""
        raw = (target or "").strip()
        if not raw:
            return "切换失败：没有给出目录。当前绑定没有改。"
        resolved = resolve_workspace_target(raw)
        if resolved is None:
            return f"切换失败：没有这个工作区（{raw}）。当前绑定没有改。"
        if not Path(resolved).is_dir():
            return f"切换失败：目录不存在：{resolved}。当前绑定没有改。"
        target_path = Path(resolved).resolve()
        session = self.store.get(chat_id) or {}
        current = self._workspace_for(session)
        try:
            if Path(current).resolve() == target_path:
                return (
                    f"已经在{workspace_label(target_path)}：{target_path}。"
                    "继续在这个目录处理，不要再次切换。"
                )
        except OSError:
            pass
        self._pending_rebind[chat_id] = str(target_path)
        self.runtime.request_cancel(chat_id)
        return (
            f"目录存在，已记下切换到{workspace_label(target_path)}：{target_path}。"
            "本轮会停止。不要再读或改当前目录。"
            "这句话只是换目录时，桥只完成切换；"
            "这句话里还有要处理的问题时，桥会在新目录里重新处理。"
        )

    def _agent_bind_group_default(
        self,
        feishu_chat_id: str,
        chat_type: str,
        sender_open_id: str,
        target: str,
    ) -> str:
        """只改这个群以后新话题的默认目录。不改当前话题，也不停止本轮。"""
        if (chat_type or "") == "p2p" or not (feishu_chat_id or "").strip():
            return "设置失败：只有群可以设置以后新话题的默认目录。当前话题目录没有改。"
        if not self.perms.can(sender_open_id, "bind_chat"):
            return "设置失败：这一轮的发送者没有「改群的设置」权限。群默认和当前话题都没有改。"
        raw = (target or "").strip()
        if not raw:
            return "设置失败：没有给出目录。群默认和当前话题都没有改。"
        resolved = resolve_workspace_target(raw)
        if resolved is None or not Path(resolved).is_dir():
            return f"设置失败：目录不存在（{raw}）。群默认和当前话题都没有改。"
        target_path = Path(resolved).resolve()
        self.store.set_group_default(feishu_chat_id, str(target_path))
        self._emit(f"群 {feishu_chat_id} 默认目录改为 {target_path}")
        return (
            f"已记下本群以后新话题的默认目录：{workspace_label(target_path)}（{target_path}）。"
            "当前这条话题的工作目录没有改，请继续在当前目录处理。"
            f"未设置的群仍使用默认工作区：{self.config.workspace}。"
        )

    def _commit_agent_rebind(self, chat_id: str, workspace: str, agent_id: str, chat_type: str) -> None:
        path = resolve_workspace_target(str(workspace))
        if path is None:
            raise RuntimeError("只能绑定管理员已配置且仍存在的工作区。")
        agent_id = (agent_id or "").strip()
        self.store.rebind(chat_id, agent_id, chat_type=chat_type or None, workspace=str(path.resolve()), status="idle")
        self._drain_agent_cleanup()
        self._notify_sessions()
        self._emit(f"对话 {chat_id} 工作区改为 {path.resolve()}")

    def _settle_agent_rebind(
        self,
        chat_id: str,
        data: Any,
        workspace: str,
        agent_id: str,
        chat_type: str,
        text: str,
        *,
        interrupted: bool = False,
    ) -> None:
        """记下切换。整句只是换目录就停；这句话里还有问题时，才在新目录里重做。"""
        self._commit_agent_rebind(chat_id, workspace, agent_id, chat_type)
        label = workspace_label(workspace)
        session = self.store.get(chat_id) or {}
        engine = backend_label(
            self.store.get_chat_agent(str(session.get("feishu_chat_id") or ""))["backend"]
            or self.config.default_backend
        )
        switch_only = workspace_switch_request(text) is not None
        if switch_only:
            note = (
                f"目录存在，已切换到{label}：{workspace}\n"
                f"下一条留言会在这个目录里新开 {engine} 对话。"
            )
            self.store.append_turn(chat_id, "assistant", note)
            self._notify_sessions()
            self._mark_status(chat_id, note, running=False)
            return
        if interrupted:
            note = (
                f"目录存在，已把这个对话切换到{label}：{workspace}\n"
                "正在这个目录里重新处理刚才的问题。"
            )
            self._mark_status(chat_id, note, running=False)
        else:
            note = f"目录存在，已切换到{label}：{workspace}"
            self.store.append_turn(chat_id, "assistant", note)
            self._notify_sessions()
            self._mark_status(chat_id, note, running=False)
        self._enqueue(
            chat_id,
            data,
            prompt_override=None,
            quiet=True,
            workspace=workspace,
            fresh_agent=True,
            replay=True,
        )

    def _reset_chat(self, chat_id, *, expected_seq, accept_after_ms=None, keep_thread=False):
        removed = self.store.remove(chat_id, expected_seq=expected_seq, cleanup=True)
        if expected_seq and removed is None:
            return False
        mark = _now_ms() if accept_after_ms is None else accept_after_ms
        self._chat_accept_after[chat_id] = max(mark, self._chat_accept_after.get(chat_id, 0))
        self._quote_pending.pop(chat_id, None)
        if not keep_thread:
            self._forget_thread(chat_id)
        self._notify_sessions()
        self._emit(f"已关闭对话 chat_id={chat_id} seq={expected_seq} 本地记录已保留")
        return True

    def _drain_agent_cleanup(self):
        drain(self.store, self.runtime, self._emit)

    def _retry_agent_cleanup(self):
        now = time.monotonic()
        if now >= self._next_agent_cleanup:
            self._next_agent_cleanup = now + 60
            if self.store.cleanup_jobs():
                threading.Thread(target=self._drain_agent_cleanup, name="session_cleanup", daemon=True).start()

    def close_chat(self, chat_id, *, expected_seq=None):
        seq = self.store.current_seq(chat_id) if expected_seq is None else expected_seq
        if not seq:
            return False
        with self._chat_lock(chat_id):
            closed = self._reset_chat(chat_id, expected_seq=seq)
        self._drain_agent_cleanup()
        return closed

    def close_all(self):
        for item in self.store.list_sessions():
            self.close_chat(item["chat_id"], expected_seq=item["seq"])
