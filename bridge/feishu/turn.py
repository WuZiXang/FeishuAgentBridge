from __future__ import annotations

import json
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from bridge.feishu.ack_queue import finish_form_submit_log, wait_card_ack
from bridge.feishu.api_call import call_feishu
from bridge.feishu.cards import (
    ask_card,
    ask_plain_text,
    closed_card,
    format_elapsed,
    plan_card,
    post_body,
    status_card,
    summary_card,
    timeout_card,
    waiting_card,
)
from bridge.feishu.gate import SubmittedForm, TurnGate
from bridge.feishu.media.attachments import (
    build_prompt,
    cleanup_old_files,
    inbox_dir,
    materialize_attachments,
    outbox_dir,
)
from bridge.feishu.media.history import (
    download_history_media,
    fetch_chat_history,
    history_excerpt,
    register_source,
)
from bridge.feishu.media.parse import Attachment, CLOUD_KINDS, HISTORY_MEDIA_KINDS, message_sender_open_id, parse_message, sender_is_bot
from bridge.feishu.media.cloud import read_feishu_document
from bridge.feishu.media.quotes import (
    MAX_QUOTE_CHAIN,
    continue_quote_chain,
    fetch_message_page,
    fetch_quoted_context,
    prepare_quoted_turns,
    quote_seed_ids,
)
from bridge.feishu.topics import aside_for_prompt
from bridge.feishu.outbox import (
    DOC_EXTS, IMAGE_EXTS, _is_cover, drop_new_outbox_files, feishu_file_name, select_txt_outbox_files, snapshot_outbox,
)
from bridge.feishu.reply_links import delivery_requested, feishu_text
from bridge.config import backend_label, backend_of_agent, normalize_backend, resolve_workspace_target
from bridge.permissions import CAP_NAMES, denied_text
from bridge.feishu.rules import SUPPORTED_TYPES, stopped_followup, topic_thread
from bridge.paths import INBOX_DIR, outbox_root
from bridge.prompts import TurnFacts, turn_context

LANE_RECONNECT_WAIT_SEC = 1.0
RESULT_CARD_CHARS = 8000
# 按当前消息语境挑选回应，同类消息也可以有不同表情。
REACTION_CHOICES = (
    (("故障", "紧急", "崩溃", "报错", "bug", "失败", "异常", "修复"), ("THINKING", "MUSCLE")),
    (("谢谢", "感谢", "辛苦", "厉害", "棒", "thank"), ("THANKS", "BLUSH", "FINGERHEART")),
    (("恭喜", "太好了", "成功了", "搞定了", "完成了"), ("APPLAUSE", "YEAH", "THUMBSUP")),
    (("你好", "早上好", "晚上好", "hello", "hi "), ("WAVE", "SMILE", "BLUSH")),
    (("头像", "图片", "卡通", "人设", "设计", "画"), ("WITTY", "THINKING", "MUSCLE")),
)


def message_reaction(data: Any) -> str:
    try:
        text = parse_message(data).text.casefold()
    except (AttributeError, TypeError, ValueError):
        text = ""
    for keywords, choices in REACTION_CHOICES:
        if any(keyword in text for keyword in keywords):
            return random.choice(choices)
    return random.choice(("THINKING", "MUSCLE", "OK"))


# 接在旁白后面，标出这一轮要回答的那一条。旁白只在群话题里有，那里只有 @ 了机器人的消息才会开一轮，
# 所以这句话总是成立；它和旁白标题里的「还没被@」正好相对。
ASIDE_END_MARK = "【这一条 @ 了你，请回答】"
# 带引用时 build_prompt 已经用这个标签标出了当前这一句。
CURRENT_MESSAGE_MARK = "【当前用户这条消息】"
# 群记忆最多这么多字。它在每条新对话的第一轮都要带上，不能无限长。
CHAT_MEMORY_MAX_CHARS = 2000
# 群成员一页 100 人，最多翻这么多页。
CHAT_MEMBER_MAX_PAGES = 10
PROGRESS_HEARTBEAT_SEC = 30.0
# 提问人等得比这个久时，结果另发新消息（群里 @ 提问人），不写进进度卡片。卡片更新本身不推送通知。
DONE_NOTIFY_AFTER_SEC = 60.0


def _attachment_limit_note(names: list[str], caps: frozenset) -> str:
    if "send_files" in caps:
        return ""
    formats = {"" if _is_cover(path) else path.suffix.lower() for path in map(Path, names)}
    supported = DOC_EXTS | IMAGE_EXTS | {".mp4"}
    notes = []
    if ".txt" in formats and "send_txt" not in caps:
        notes.append(f"你缺少回传 TXT 的权限，开通「{CAP_NAMES['send_txt']}」或「{CAP_NAMES['send_files']}」任一项即可。")
    if (formats & supported) - {".txt"}:
        notes.append(f"回传非 TXT 附件缺少「{CAP_NAMES['send_files']}」权限。")
    if formats - supported:
        notes.append("有文件的格式不支持单独回传。")
    return "".join(notes)


INBOX_CLEANUP_INTERVAL_SEC = 6 * 3600


def _with_elapsed(summary: str, started: float) -> str:
    return f"{summary}\n\n<font color='grey'>已用时 {format_elapsed(time.monotonic() - started)}</font>"


_PLACEHOLDER_PROGRESS = frozenset({"正在思考", "正在整理回复"})
_FORM_WAIT_PROGRESS = frozenset({"等待你选择", "等待你确认计划"})
_BARE_PROGRESS = frozenset({"查看", "搜索", "修改", "执行"})
_PURPOSE_LIMIT = 60


def progress_should_wait(summary: str, form_open: bool) -> bool:
    """填写卡还开着，或这句就是在等用户点卡片时，不改进度卡。"""
    if form_open:
        return True
    return (summary or "").strip() in _FORM_WAIT_PROGRESS


def progress_purpose(text: str) -> str:
    """用户原话的第一句。只用来认出「不要写回卡片」的那句，不再当作进度。"""
    line = " ".join((text or "").split())
    for sep in ("。", "！", "？", "\n"):
        if sep in line:
            line = line.split(sep, 1)[0].strip()
            break
    if len(line) > _PURPOSE_LIMIT:
        line = line[: _PURPOSE_LIMIT - 1] + "…"
    return line


_BARE_RUNNING = {
    "查看": "正在查看",
    "搜索": "正在搜索",
    "修改": "正在修改",
    "执行": "正在执行",
}


def _is_user_goal(text: str, purpose: str) -> bool:
    goal = (purpose or "").strip().rstrip("…")
    shown = (text or "").strip().rstrip("…")
    return bool(goal) and shown == goal


def progress_with_purpose(summary: str, purpose: str) -> str:
    """卡片写当前步骤。查看、搜索、修改、执行不换成用户的原话。"""
    text = (summary or "").strip()
    if _is_user_goal(text, purpose):
        return "正在处理"
    head, _, status = text.partition("（")
    running = _BARE_RUNNING.get(head)
    if running is None:
        return text
    if status:
        return f"{running}（{status}"
    return running


def handing_ack(backend: str) -> str:
    """进度卡开头点明这一轮交给哪个后端。"""
    return f"已收到，正在交给 {backend_label(backend)}…"


def progress_with_pin(summary: str, pinned: str, current: str = "") -> str:
    """构建号优先。正在思考、正在整理回复只在卡片还没有内容时使用。"""
    note = (pinned or "").strip()
    if note:
        return note
    incoming = (summary or "").strip()
    kept = (current or "").strip()
    if not incoming or incoming in _PLACEHOLDER_PROGRESS:
        if kept and kept not in _PLACEHOLDER_PROGRESS:
            return kept
        return incoming or "正在思考"
    return incoming


def waited_seconds(received_mono: float | None, turn_seconds: float) -> float:
    """从桥收到这条消息到现在过了多久，含排队和准备时间。只用本机单调时钟，不受本机与飞书服务器时差影响。"""
    if not received_mono:
        return turn_seconds
    return max(turn_seconds, time.monotonic() - received_mono)


def notify_wait_seconds(
    *,
    form_answered_at: float | None,
    now: float,
    received_mono: float | None,
    turn_seconds: float,
) -> float:
    """决定要不要另发时用的等待。交回过填写表就只看最后一次交回之后；否则从收到消息算起。"""
    if form_answered_at is not None:
        return max(0.0, now - form_answered_at)
    return waited_seconds(received_mono, turn_seconds)


_DOWNLOAD_KINDS = HISTORY_MEDIA_KINDS | {"merge"}


def model_read_prompt(result: dict[str, Any]) -> bool:
    """正常结束算读到了。停掉或失败时，要有模型写出的内容才算；运行结束占位不算。"""
    status = str(result.get("status") or "").lower()
    if status in {"finished", "success"}:
        return True
    if "saw_output" in result:
        return bool(result.get("saw_output"))
    text = str(result.get("result") or "").strip()
    if not text or text.startswith("Cursor 运行结束，状态:"):
        return False
    return True


def attachments_missing(parsed: Any) -> bool:
    """要下载的附件没有落到本地，这句就不能算交完。"""
    if parsed is None:
        return False
    for item in getattr(parsed, "attachments", None) or []:
        if str(getattr(item, "kind", "") or "") not in _DOWNLOAD_KINDS:
            continue
        if getattr(item, "deferred_ref", ""):
            continue
        if getattr(item, "error", "") or not getattr(item, "local_path", ""):
            return True
    return False


def should_commit_delivery(result: dict[str, Any], parsed: Any = None) -> bool:
    """没读到，或文件没落下，都不销账。下一句会再打开并下载。"""
    return model_read_prompt(result) and not attachments_missing(parsed)


def should_mention(*, long_wait: bool, stopped: bool, timed_out: bool, chat_type: str) -> bool:
    """等得久的群聊结果 @ 提问人。用户自己发 /stop 停止的不 @，超时自动停止的照样 @；单聊不 @。"""
    if not long_wait or (chat_type or "") in {"", "p2p"}:
        return False
    return not stopped or timed_out


def filter_mention_ids(raw: Any, *, limit: int = 5) -> tuple[list[str], list[str]]:
    """留下 ou_ 开头的 id，去重并按上限截断。超限、非 ou_ 和机器人放进没留下的名单。"""
    from bridge.feishu.mentions import is_bot_id

    kept: list[str] = []
    dropped: list[str] = []
    seen: set[str] = set()
    items = raw if isinstance(raw, list) else []
    for item in items:
        oid = str(item or "").strip()
        if not oid or oid in seen:
            continue
        seen.add(oid)
        # 机器人之间互相 @ 会一直来回，所以发出去的消息不 @ 任何机器人。
        if not oid.startswith("ou_") or is_bot_id(oid) or len(kept) >= limit:
            dropped.append(oid)
            continue
        kept.append(oid)
    return kept, dropped


def reply_mention_ids(sender: str, extras: Any, *, include_sender: bool) -> list[str]:
    """正式回复的 @ 名单。include_sender 为假时只返回 extras 里留下的 id。"""
    kept, _dropped = filter_mention_ids(extras, limit=5)
    ids: list[str] = []
    if include_sender:
        ids.extend(filter_mention_ids([str(sender or "").strip()], limit=1)[0])
    for oid in kept:
        if oid not in ids:
            ids.append(oid)
    return ids[:5]


def result_goes_to_card(*, has_card: bool, stopped: bool, long_wait: bool, length: int) -> bool:
    """等得不久、没停止、也不超长的结果写进进度卡片；其余另发新消息，新消息才会推送。"""
    return has_card and not stopped and not long_wait and length <= RESULT_CARD_CHARS


@dataclass
class _Turn:
    """一轮处理里各步共用的状态。"""

    data: Any
    chat_id: str
    chat_type: str
    message_id: str
    job_gen: int | None
    queued: bool
    replay: bool
    job_halt: int | None = None
    text: str = ""
    parsed: Any = None
    prompt: str = ""
    workspace: Path | None = None
    agent_id: str | None = None
    mode: str = "agent"
    model_override: str | None = None
    # 这一轮用哪个后端、思考强度和 Fast，以及发送者有哪些能力项。
    backend: str = "cursor"
    effort: str = ""
    fast: str = ""
    caps: frozenset = frozenset()
    backend_switched: bool = False
    initial_binding: str | None = None
    sender_open_id: str = ""
    # 发送者是群里别的机器人；这一句还 @ 了别的机器人。
    sender_is_bot: bool = False
    mentions_bots: bool = False
    committed: bool = False
    inbox: Path | None = None
    outbox: Path | None = None
    started: float = 0.0
    flush_outbox: Callable[[], None] = field(default=lambda: None)
    gate: Any = None
    delivered_files: set[str] = field(default_factory=set)
    referenced_files: set[str] = field(default_factory=set)
    combined_txt: str = ""


class TurnMixin:
    def _maybe_cleanup_inbox(self) -> None:
        now = time.monotonic()
        if self._last_inbox_cleanup and now - self._last_inbox_cleanup < INBOX_CLEANUP_INTERVAL_SEC:
            return
        self._last_inbox_cleanup = now
        executor = self._executor
        if executor is None:
            return

        def work() -> None:
            try:
                removed = cleanup_old_files(INBOX_DIR) + cleanup_old_files(outbox_root(), per_turn=True)
            except Exception as exc:
                self._emit(f"清理收发件箱失败: {exc}")
                return
            if removed:
                self._emit(f"已清理收发件箱里超过 7 天的文件 {removed} 个")

        try:
            executor.submit(work)
        except RuntimeError:
            pass

    def _current_gate(self, chat_id: str) -> TurnGate | None:
        with self._gate_lock:
            return self._gates.get(chat_id)

    def _open_progress_hold(self, chat_id: str) -> dict[str, bool]:
        hold = {"stopped": False}
        with self._api_lock:
            self._progress_hold[chat_id] = hold
        return hold

    def _silence_progress(self, chat_id: str) -> None:
        with self._api_lock:
            hold = self._progress_hold.get(chat_id)
            if hold is not None:
                hold["stopped"] = True

    def _card_progress_open(self, chat_id: str) -> tuple[int, bool]:
        """点击当时的代数，以及进度卡片是否还接受「正在继续」。"""
        if not chat_id:
            return 0, False
        with self._api_lock:
            epoch = self._card_epoch.get(chat_id, 0)
            hold = self._progress_hold.get(chat_id)
            return epoch, not (hold is not None and hold.get("stopped"))

    def _seal_card_epoch(self, chat_id: str) -> None:
        """这一轮结束后加一代。晚到的进度更新对不上代数，就不再改卡片。"""
        if not chat_id:
            return
        with self._api_lock:
            hold = self._progress_hold.get(chat_id)
            if hold is not None:
                hold["stopped"] = True
            self._card_epoch[chat_id] = self._card_epoch.get(chat_id, 0) + 1

    def _card_update_blocked(self, chat_id: str, *, running: bool, epoch: int | None) -> bool:
        """调用时已持有 _api_lock。停止之后不再把卡片改回进行中。"""
        if epoch is not None and self._card_epoch.get(chat_id, 0) != epoch:
            return True
        if epoch is not None and running:
            hold = self._progress_hold.get(chat_id)
            if hold is not None and hold.get("stopped"):
                return True
        return False

    def _mark_status(
        self,
        chat_id: str,
        text: str,
        *,
        running: bool,
        limit: int = 500,
        epoch: int | None = None,
        template: str | None = None,
        subtitle: str = "",
    ) -> bool:
        if self.store.is_stale(chat_id):
            return False
        with self._api_lock:
            if self._card_update_blocked(chat_id, running=running, epoch=epoch):
                return False
            message_id = self._status_ids.get(chat_id) or ""
            if not message_id:
                return False
            view = self._progress_views.get(chat_id) if running else None
            if view is not None:
                view["summary"] = text
                text = _with_elapsed(text, view["started"])
        try:
            self._patch_post(
                message_id,
                text,
                chat_id=chat_id,
                running=running,
                limit=limit,
                epoch=epoch,
                template=template,
                subtitle=subtitle,
            )
        except Exception as exc:
            self._emit(f"更新进度卡片失败: {exc}")
            return False
        return True

    def _quote_cursor(self, conv_id: str) -> dict:
        """新对话第一句没拉完的话题分页。内存里没有时看账本：重启之后模型带 continue_quotes 还能接着读。"""
        cursor = self._quote_pending.get(conv_id)
        if not cursor:
            cursor = self.store.quote_cursor(conv_id)
            if cursor:
                self._quote_pending[conv_id] = cursor
        return cursor or {}

    def _set_quote_cursor(self, conv_id: str, cursor: dict | None) -> None:
        if self.store.is_stale(conv_id):
            return
        if cursor:
            self._quote_pending[conv_id] = cursor
        else:
            self._quote_pending.pop(conv_id, None)
        self.store.set_quote_cursor(conv_id, cursor or {})

    def _quote_preview(self, turn, namespace, refs):
        body = (turn.text or "").strip()
        if len(body) > 500:
            ref = register_source(refs, namespace, turn.message_id, "detail", turn.message_id, "完整消息")
            preview, _ = history_excerpt(body, 500)
            return f"{preview} [完整消息 {ref}，用 download_history_media 打开]"
        return body

    def _continued_quote(self, conv_id, turn):
        namespace = f"{conv_id}/{self.store.expected_generation(conv_id)}"
        refs = {}
        lines = [self._quote_preview(turn, namespace, refs) or "[附件]"]
        for item in turn.attachments:
            if item.kind in CLOUD_KINDS and item.url not in lines[0]:
                lines.append(item.url)
            elif item.kind in HISTORY_MEDIA_KINDS | {"merge", "folder", "detail"} and item.key:
                ref = register_source(refs, namespace, item.source_message_id or turn.message_id,
                                      item.kind, item.key, item.name, resource_message_id=item.resource_message_id)
                lines.append(f"{item.name or item.kind} [{ref}]")
        if refs and not self.store.save_history_refs(conv_id, refs):
            return "这一轮已经结束。"
        return "\n".join(lines)

    def _continue_quotes(self, conv_id: str, chat_id: str, check=None) -> str:
        if check:
            check()
        if self.store.has_pending_messages(conv_id):
            if self._lark_client is None:
                return "飞书客户端还没就绪，读不到更早的引用。"
            page = self.store.take_pending_messages(conv_id, MAX_QUOTE_CHAIN)
            rejected: set[str] = set()
            try:
                turns, links = call_feishu(
                    self, lambda: fetch_message_page(
                        self._lark_client, page, self._emit, check=check,
                        allow_message=self._context_filter(chat_id), rejected_ids=rejected,
                    )
                )
                if check:
                    check()
            except Exception as exc:
                self.store.restore_pending_messages(conv_id, page)
                self._emit(f"继续读取引用失败: {exc}")
                return f"读取更早的引用失败：{exc}"
            self._absorb_quote_page(conv_id, "", turns, links, [], [], rejected)
            shown = {turn.message_id for turn in turns if turn.message_id}
            missing = [item for item in page if item not in shown and item not in rejected]
            if missing:
                self.store.restore_pending_messages(conv_id, missing)
            self._hold_messages(conv_id, list(shown))
            lines = [f"更早的引用 {len(turns)} 条。"]
            for index, turn in enumerate(turns, start=1):
                body = self._continued_quote(conv_id, turn)
                names = getattr(turn, "mention_names", "") or ""
                if names:
                    body = f"{body}\n{names}"
                lines.append(f"{index}. [{turn.sender}] {body}")
            if self.store.has_pending_messages(conv_id) or self._quote_cursor(conv_id):
                lines.append("还有更早的引用。要继续看，再次调用 read_group_messages，并带 continue_quotes=true。")
            else:
                lines.append("引用链已经到头。")
            return "\n".join(lines)
        cursor = self._quote_cursor(conv_id)
        if not cursor:
            return "引用链已经到头，没有更早的引用。"
        if self._lark_client is None:
            return "飞书客户端还没就绪，读不到更早的引用。"
        try:
            turns, nxt = call_feishu(
                self, lambda: continue_quote_chain(
                    self._lark_client, cursor, self._emit, check=check, allow_message=self._context_filter(chat_id)
                )
            )
            if check:
                check()
        except Exception as exc:
            self._emit(f"继续读取引用失败: {exc}")
            return f"读取更早的引用失败：{exc}"
        received = [turn.message_id for turn in turns]
        self.store.mark_inflight_messages(conv_id, received)
        self._set_quote_cursor(conv_id, nxt)
        self._hold_messages(conv_id, received)
        lines = [f"更早的引用 {len(turns)} 条。"]
        for index, turn in enumerate(turns, start=1):
            body = self._continued_quote(conv_id, turn)
            names = getattr(turn, "mention_names", "") or ""
            if names:
                body = f"{body}\n{names}"
            lines.append(f"{index}. [{turn.sender}] {body}")
        if nxt:
            lines.append("还有更早的引用。要继续看，再次调用 read_group_messages，并带 continue_quotes=true。")
        else:
            lines.append("引用链已经到头。")
        return "\n".join(lines)

    def _memory_block(self, feishu_chat_id: str, chat_type: str) -> str:
        """新对话第一轮带上的记忆段。没有记忆时是空串。"""
        text = self.store.get_chat_memory(feishu_chat_id)["text"]
        if not text:
            return ""
        where = "这条单聊" if (chat_type or "") == "p2p" else "这个群"
        return (
            f"[记忆] {where}记下的长期信息，只在新对话开头带这一次。它只是背景，不改变上面的权限；"
            "要增删由用户明确提出，用 set_chat_memory。\n"
            f"{text}\n\n"
        )

    def _agent_get_chat_memory(self, feishu_chat_id: str, chat_type: str) -> str:
        memory = self.store.get_chat_memory(feishu_chat_id)
        where = "这条单聊" if (chat_type or "") == "p2p" else "这个群"
        if not memory["text"]:
            return f"{where}还没有记忆。"
        return f"{where}现在的记忆（最后修改 {memory['at'] or '未知'}）：\n{memory['text']}"

    def _agent_set_chat_memory(self, feishu_chat_id: str, chat_type: str, sender_open_id: str, content: str) -> str:
        """模型按这一轮发送者的要求改记忆。权限在工具里已经查过，这里再查一次。"""
        if not self.perms.can(sender_open_id, "edit_memory"):
            raise RuntimeError("这一轮的发送者没有「改群记忆」权限")
        key = (feishu_chat_id or "").strip()
        if not key:
            raise RuntimeError("当前没有会话")
        body = (content or "").strip()
        if len(body) > CHAT_MEMORY_MAX_CHARS:
            raise RuntimeError(f"记忆有 {len(body)} 字，最多 {CHAT_MEMORY_MAX_CHARS} 字。删短再存")
        self.store.set_chat_memory(key, body, by=sender_open_id)
        self._notify_sessions()
        where = "这条单聊" if (chat_type or "") == "p2p" else "这个群"
        self._emit(f"{sender_open_id} 改了 {key} 的记忆，现在 {len(body)} 字")
        if not body:
            return f"已清空{where}的记忆。"
        return f"已保存{where}的记忆，共 {len(body)} 字。以后这里新开的对话会在第一轮带上；已经在聊的对话不会重新带。"

    def clear_chat_memory(self, feishu_chat_id: str, reason: str) -> None:
        """退群时清掉这个群的记忆。"""
        key = (feishu_chat_id or "").strip()
        if not key or not self.store.get_chat_memory(key)["text"]:
            return
        self.store.set_chat_memory(key, "", by=reason)
        self._emit(f"{reason}，已清掉群 {key} 的记忆")

    def _current_chat_members(self, chat_id: str, chat_type: str) -> str:
        """给模型列出当前群的成员：名字和 open_id。单聊没有成员列表。模型不传 chat_id。

        飞书这个接口不返回机器人。列到的人顺手记进名字库，之后 lookup_mentions 和窗口都能按名字找到。
        """
        if (chat_type or "") == "p2p":
            return "这是单聊，没有群成员列表。"
        chat_id = (chat_id or "").strip()
        if not chat_id:
            return "当前没有群，拿不到成员。"
        if self._lark_client is None:
            return "飞书客户端还没就绪，拿不到成员。"
        from lark_oapi.api.im.v1 import GetChatMembersRequest

        from bridge.feishu.mentions import MentionEntry, remember_mentions

        members: list[tuple[str, str]] = []
        seen: set[str] = set()
        total = 0
        token = ""
        more = False
        for _ in range(CHAT_MEMBER_MAX_PAGES):
            builder = GetChatMembersRequest.builder().chat_id(chat_id).member_id_type("open_id").page_size(100)
            if token:
                builder = builder.page_token(token)
            request = builder.build()
            try:
                response = call_feishu(self, lambda req=request: self._lark_client.im.v1.chat_members.get(req))
            except Exception as exc:
                self._emit(f"获取群成员失败 chat={chat_id}: {exc}")
                return f"获取群成员失败：{exc}"
            if response is None or not response.success() or response.data is None:
                code = getattr(response, "code", "")
                msg = getattr(response, "msg", "")
                self._emit(f"获取群成员失败 chat={chat_id} code={code} msg={msg}")
                return (
                    f"获取群成员失败 code={code} msg={msg}。"
                    "多半是飞书应用没有开通读取群成员的权限，把这句原样告诉用户，不要猜成员。"
                )
            data = response.data
            total = int(getattr(data, "member_total", 0) or 0) or total
            for item in getattr(data, "items", None) or []:
                open_id = str(getattr(item, "member_id", "") or "").strip()
                if not open_id or open_id in seen:
                    continue
                seen.add(open_id)
                members.append((str(getattr(item, "name", "") or "").strip() or "未命名", open_id))
            token = str(getattr(data, "page_token", "") or "")
            more = bool(getattr(data, "has_more", False)) and bool(token)
            if not more:
                break
        if not members:
            return "飞书没有返回成员。"
        try:
            remember_mentions([MentionEntry(key="", name=name, open_id=open_id, is_all=False) for name, open_id in members])
        except Exception as exc:
            self._emit(f"记下群成员名字失败: {exc}")
        head = f"当前群成员 {len(members)} 人"
        if more or (total and total > len(members)):
            head += f"（群里共 {total or '更多'} 人，只列出前 {len(members)} 人）"
        head += "。不含机器人。每行是 名字 和 open_id："
        return head + "\n" + "\n".join(f"{name}  {open_id}" for name, open_id in members)

    def _current_chat_name(self, chat_id: str, chat_type: str) -> str:
        """给模型取当前群名。单聊没有群名。模型不传 chat_id。"""
        if (chat_type or "") == "p2p":
            return "这是单聊，没有群名。"
        chat_id = (chat_id or "").strip()
        if not chat_id:
            return "当前没有群，拿不到群名。"
        if self._lark_client is None:
            return "飞书客户端还没就绪，拿不到群名。"
        try:
            from lark_oapi.api.im.v1 import GetChatRequest

            request = GetChatRequest.builder().chat_id(chat_id).build()
            response = call_feishu(self, lambda: self._lark_client.im.v1.chat.get(request))
        except Exception as exc:
            self._emit(f"获取群名失败 chat={chat_id}: {exc}")
            return f"获取群名失败：{exc}"
        if response is None or not response.success():
            code = getattr(response, "code", "")
            msg = getattr(response, "msg", "")
            self._emit(f"获取群名失败 chat={chat_id} code={code} msg={msg}")
            return f"获取群名失败 code={code} msg={msg}"
        name = str(getattr(getattr(response, "data", None), "name", "") or "").strip()
        if not name:
            return "飞书没有返回群名。"
        return name

    def _read_group_history(
        self,
        conv_id: str,
        chat_id: str,
        sender_open_id: str,
        limit: Any,
        related: Any,
        resume: bool = False,
        quotes: bool = False,
        check=None,
    ) -> str:
        """给模型读当前会话最近的消息。群聊是整个群，不是只读当前话题。

        历史里的图片和文件只给编号，编号表按这条对话记下，供 download_history_media 下载。
        resume 为真时用上次的游标往更早翻。quotes 为真时继续读当前这句话没展开的引用。
        """
        if not self._known_chat_allowed(chat_id) or not self.perms.can(sender_open_id, "use"):
            return "当前会话未获授权，无法读取历史消息。"
        key = conv_id or chat_id
        if quotes:
            from bridge.feishu.mentions import restore_bot_open_id, set_bot_open_id

            previous_bot = set_bot_open_id(getattr(self, "_bot_open_id", "") or "")
            try:
                if check:
                    result = self._continue_quotes(key, chat_id, check)
                    check()
                    return result
                return self._continue_quotes(key, chat_id)
            finally:
                restore_bot_open_id(previous_bot)
        if not (chat_id or "").strip():
            return "当前没有会话，读不到历史消息。"
        if self._lark_client is None:
            return "飞书客户端还没就绪，读不到历史消息。"
        previous_cursor = self.store.history_cursor(key)
        cursor = previous_cursor if resume else None
        if resume and not cursor:
            return "已经到最旧，没有更早的消息。"
        namespace = f"{key}/{self.store.expected_generation(key)}"
        from bridge.feishu.mentions import restore_bot_open_id, set_bot_open_id

        previous_bot = set_bot_open_id(getattr(self, "_bot_open_id", "") or "")
        try:
            text, catalog, nxt, _shown = call_feishu(
                self,
                lambda: fetch_chat_history(
                    self._lark_client,
                    chat_id,
                    limit=limit,
                    sender_open_id=sender_open_id,
                    related_to_me=bool(related),
                    cursor=cursor,
                    namespace=namespace,
                    skip_ids=self.store.delivered_message_ids(key),
                    check=check,
                    allow_message=self._context_filter(chat_id),
                ),
            )
        except Exception as exc:
            self._emit(f"读取会话历史失败 chat={chat_id}: {exc}")
            return f"读取历史消息失败：{exc}"
        finally:
            restore_bot_open_id(previous_bot)
        if check:
            check()
        if self.store.is_stale(key):
            return "这一轮已经结束。"
        if not self.store.save_history_refs(key, catalog or {}, previous_cursor=previous_cursor, next_cursor=nxt or {}):
            return "历史分页位置或会话已变化，请重新读取。"
        if check:
            check()
        return text

    def _download_history_media(self, conv_id: str, chat_id: str, ids: Any, check=None) -> str:
        """按上一次 read_group_messages 给出的编号下载历史图片或文件到临时目录。"""
        if not self._known_chat_allowed(chat_id):
            return "当前会话未获授权，无法下载历史附件。"
        key = conv_id or chat_id
        catalog = self.store.history_catalog(key)
        if not catalog:
            return "还没有历史附件编号，请先调用 read_group_messages。"
        before = set(catalog)
        namespace = f"{key}/{self.store.expected_generation(key)}"
        try:
            result = download_history_media(
                self._lark_client, chat_id, catalog, ids, namespace=namespace,
                check=check, allow_message=self._context_filter(chat_id),
            )
            if check:
                check()
            if not self.store.save_history_refs(key, {k: v for k, v in catalog.items() if k not in before}):
                return "这一轮已经结束。"
            if check:
                check()
            return result
        except Exception as exc:
            self._emit(f"下载历史图片或文件失败 chat={chat_id}: {exc}")
            return f"下载失败：{exc}"

    def _enqueue(
        self,
        chat_id: str,
        data: Any,
        prompt_override: str | None,
        *,
        quiet: bool = False,
        workspace: str | None = None,
        fresh_agent: bool = False,
        replay: bool = False,
    ) -> None:
        with self._lane_lock:
            queue = self._queues.setdefault(chat_id, deque())
            ahead = bool(queue)
            lane_busy = chat_id in self._lane_alive or self.runtime.is_running(chat_id)
            busy = ahead or lane_busy
            queue.append(
                {
                    "data": data,
                    "gen": self._gen.get(chat_id, 0),
                    "halt": self._halt.get(chat_id, 0),
                    "queued": ahead or (lane_busy and not replay),
                    "replay": replay,
                    "prompt_override": prompt_override,
                    "workspace": workspace,
                    "fresh_agent": fresh_agent,
                }
            )
            start = chat_id not in self._lane_alive
            if start:
                self._lane_alive.add(chat_id)
        if start:
            threading.Thread(
                target=self._lane_loop,
                args=(chat_id,),
                name=f"lane_{chat_id[-6:]}",
                daemon=True,
            ).start()
        reacted = False
        if not quiet and not replay:
            reacted = self._react(data, message_reaction(data))
        if busy and not quiet and not replay and not reacted:
            self._reply(
                data,
                "已记下。当前这轮结束后，会接着这个对话处理这条留言。",
                quote_user=True,
            )

    def _lane_loop(self, chat_id: str) -> None:
        # 退出前必须在锁里把自己从 _lane_alive 去掉，否则之后的留言只排队、没人处理。
        # 长连接重连的空档里先等着，不丢排队的留言。
        while True:
            with self._lane_lock:
                if not self._want_running:
                    self._queues.pop(chat_id, None)
                    self._lane_alive.discard(chat_id)
                    return
                queue = self._queues.get(chat_id)
                if not queue:
                    self._lane_alive.discard(chat_id)
                    return
                job = queue.popleft() if self._running else None
            if job is None:
                time.sleep(LANE_RECONNECT_WAIT_SEC)
                continue
            try:
                self._process_message(job)
            except Exception as exc:
                self._emit(f"处理排队消息失败 chat_id={chat_id}: {exc}")

    def _process_message(self, payload: Any) -> None:
        job = payload if isinstance(payload, dict) and "data" in payload else {"data": payload}
        data = job["data"]
        # 只在真正停止时放弃。长连接重连的空档里 Open API 照常可用，取出的任务继续处理。
        if not self._want_running:
            return
        message = data.event.message
        turn = _Turn(
            data=data,
            chat_id=self._session_id(data),
            chat_type=message.chat_type or "",
            message_id=message.message_id,
            job_gen=job.get("gen"),
            queued=bool(job.get("queued")),
            replay=bool(job.get("replay")),
            job_halt=job.get("halt"),
        )
        if self._superseded(turn) or self._halted(turn):
            return
        with self._chat_lock(turn.chat_id), self.store.turn_scope(turn.chat_id):
            # 留言排队期间，管理员可能已撤回会话或用户授权。
            if not self._may_use(data):
                return
            try:
                if not self._prepare_turn(turn, job):
                    self._restore_turn_messages(turn)
                    return
                if self._superseded(turn):
                    return
                turn.initial_binding = self.store.bound_agent(turn.chat_id)
                result = self._run_turn(turn)
                if result is not None:
                    self._finish_turn(turn, result)
                elif not turn.committed:
                    self._restore_turn_messages(turn)
            except Exception as exc:
                if not turn.committed:
                    self._restore_turn_messages(turn)
                self._fail_turn(turn, exc)
            finally:
                self._force_topic.discard(turn.chat_id)

    def _superseded(self, turn: _Turn) -> bool:
        """排队期间有人开了新对话，这一轮作废。"""
        return (turn.job_gen is not None and turn.job_gen != self._gen.get(turn.chat_id, 0)) or self.store.is_stale(turn.chat_id)

    def _halted(self, turn: _Turn) -> bool:
        """这一轮排上之后有人发了 /stopall。只在交给模型之前看；已经在跑的那一轮由取消去停。"""
        return turn.job_halt is not None and turn.job_halt != self._halt.get(turn.chat_id, 0)

    def _absorb_quote_page(
        self,
        chat_id: str,
        message_id: str,
        quoted: list[Any],
        links: dict[str, list[str]],
        extra_ids: list[str],
        seeds: list[str],
        rejected: set[str] | None = None,
    ) -> None:
        if rejected:
            seeds = [mid for mid in seeds if mid not in rejected]
            links = {mid: [item for item in targets if item not in rejected]
                     for mid, targets in links.items() if mid not in rejected}
            extra_ids = [mid for mid in extra_ids if mid not in rejected]
        self.store.remember_message_links(chat_id, links)
        if message_id and seeds:
            self.store.remember_message_links(chat_id, {message_id: seeds})
        shown = {item.message_id for item in quoted if getattr(item, "message_id", "")}
        pending: list[str] = []
        for targets in links.values():
            pending.extend(targets)
        pending.extend(extra_ids)
        pending.extend(seeds)
        self.store.enqueue_pending_messages(
            chat_id,
            [item for item in pending if item not in shown and item != message_id],
        )
        self.store.mark_inflight_messages(chat_id, list(shown) + ([message_id] if message_id else []))

    def _drain_quote_page(self, data: Any, chat_id: str, message_id: str, known_ids: set[str]) -> list[Any]:
        seeds = quote_seed_ids(data, message_id)
        self.store.enqueue_pending_messages(chat_id, [item for item in seeds if item not in known_ids])
        linked: list[str] = []
        for seed in seeds:
            if seed in known_ids:
                linked.extend(self.store.message_links(chat_id, seed))
        self.store.enqueue_pending_messages(chat_id, linked)
        page = self.store.take_pending_messages(chat_id, MAX_QUOTE_CHAIN)
        if not page or self._lark_client is None:
            if page:
                self.store.restore_pending_messages(chat_id, page)
            return []
        rejected: set[str] = set()
        quoted, links = fetch_message_page(
            self._lark_client, page, self._emit, allow_message=self._context_filter(data.event.message.chat_id),
            rejected_ids=rejected,
        )
        self._absorb_quote_page(chat_id, message_id, quoted, links, [], seeds, rejected)
        shown = {item.message_id for item in quoted if item.message_id}
        missing = [item for item in page if item not in shown and item not in rejected]
        if missing:
            self.store.restore_pending_messages(chat_id, missing)
        return quoted

    def _hold_messages(self, chat_id: str, message_ids: list[str]) -> None:
        if self.store.is_stale(chat_id):
            return
        bucket = getattr(self, "_held_message_ids", None)
        if bucket is None:
            bucket = {}
            self._held_message_ids = bucket
        current = bucket.setdefault(chat_id, [])
        for item in message_ids:
            text = str(item or "").strip()
            if text and text not in current:
                current.append(text)

    def _pop_held_messages(self, chat_id: str) -> list[str]:
        bucket = getattr(self, "_held_message_ids", None) or {}
        return list(bucket.pop(chat_id, []))

    def _pop_taken_aside(self, chat_id: str) -> list[str]:
        """这一轮组提示词时取走的话题旁白。"""
        bucket = getattr(self, "_taken_aside", None) or {}
        return list(bucket.pop(chat_id, []))

    def _restore_turn_messages(self, turn: _Turn) -> None:
        """这一轮没交给模型，记下的消息和话题旁白回到待交付。开新对话后作废的一轮直接丢掉；转去新话题的这一句已经读过，销账。"""
        held = self._pop_held_messages(turn.chat_id)
        aside = self._pop_taken_aside(turn.chat_id)
        if self._superseded(turn) or self._historical_reason(turn.data):
            return
        with self.store.atomic():
            self._commit_staged_outbound(turn.chat_id)
            self.store.restore_pending_aside(turn.chat_id, aside)
            if turn.chat_id in self._pending_new_topic:
                self.store.commit_delivered_messages(turn.chat_id, held)
            else:
                self.store.restore_pending_messages(turn.chat_id, held)

    def _commit_staged_outbound(self, chat_id):
        self.store.settle_delivery(chat_id, [], [], True)

    def _prepare_turn(self, turn: _Turn, job: dict[str, Any]) -> bool:
        """解析消息、补引用和附件、定工作区，记下这一轮的提问。返回 False 表示已经答复或放弃。"""
        data = turn.data
        message = data.event.message
        chat_id = turn.chat_id
        message_type = message.message_type
        if not self._want_running or self._superseded(turn) or self._halted(turn) or self._reject_historical(data):
            return False
        if str((self.store.get(chat_id) or {}).get("status") or "") == "已退出":
            return False
        unsupported = (
            f"暂不支持的消息类型: {message_type}。请发送文本、图片、视频、文件，"
            f"或使用 {self.config.new_chat_command} 重开对话。"
        )
        if message_type not in SUPPORTED_TYPES:
            self._reply(data, unsupported)
            return False
        try:
            parsed = parse_message(data)
        except ValueError:
            self._reply(data, unsupported)
            return False
        prompt_override = job.get("prompt_override")
        fresh_agent = bool(job.get("fresh_agent"))
        from bridge.feishu.mentions import (
            mention_entries,
            names_line,
            other_bot_names,
            remember_mentions,
            set_bot_open_id,
            restore_bot_open_id,
            text_for_model,
        )

        bot_open_id = getattr(self, "_bot_open_id", "") or ""
        previous_bot = set_bot_open_id(bot_open_id)
        entries = mention_entries(message, included_ids=parsed.mention_ids if message.message_type == "post" else None)
        remember_mentions(entries, bot_open_id)
        shown = parsed.text if message_type == "post" else text_for_model(parsed.text, entries, bot_open_id)
        turn.text = prompt_override if prompt_override is not None else shown
        mention_note = names_line(entries, bot_open_id)
        turn.sender_open_id = message_sender_open_id(data)
        turn.sender_is_bot = sender_is_bot(data)
        turn.mentions_bots = bool(other_bot_names(entries, bot_open_id))
        session = self.store.get(chat_id)
        job_workspace = str(job.get("workspace") or "").strip()
        workspace = (
            Path(job_workspace)
            if job_workspace
            else self._workspace_for(session, chat_type=turn.chat_type, feishu_chat_id=str(message.chat_id or ""))
        )
        workspace = resolve_workspace_target(str(workspace))
        if workspace is None:
            self._reply(data, "工作区未授权或不存在。请发送「重新绑定工作区到默认」或联系管理员。")
            restore_bot_open_id(previous_bot)
            return False
        if session is None:
            if self._superseded(turn) or self._reject_historical(data) or self.store.is_stale(chat_id):
                restore_bot_open_id(previous_bot)
                return False
            self.store.upsert(chat_id, chat_type=turn.chat_type, feishu_chat_id=str(message.chat_id or ""))
        existing = str((self.store.get(chat_id) or {}).get("agent_id") or "").strip()
        if existing and self.store.is_forgotten(existing):
            existing = ""
        # 这个群或单聊换了后端：这一句会新开对话（见下面）。上文要按新对话整段带上，
        # 不能按旧对话的已交付账把父消息、话题根和引用跳过。
        binding = self.store.get_chat_agent(str(message.chat_id or ""), self.config.default_backend)
        backend_now = normalize_backend(binding["backend"] or self.config.default_backend)
        if backend_now not in self.config.enabled_backends:
            self._reply(data, "当前会话绑定的后端已停用，请管理员重新绑定。")
            restore_bot_open_id(previous_bot)
            return False
        switching = bool(existing) and backend_of_agent(existing) != backend_now
        continuing = bool(existing) and not fresh_agent and not switching
        if not continuing:
            self.store.clear_delivered_messages(chat_id, keep_pending=True)
        else:
            self.store.requeue_inflight_messages(chat_id)
        known_ids = self.store.delivered_message_ids(chat_id) if continuing else set()
        parsed = self._attach_context(
            data,
            chat_id,
            turn.message_id,
            parsed,
            include_history=not continuing,
            known_ids=known_ids,
        )
        prompt = build_prompt(parsed, turn.text, mention_note)
        aside = aside_for_prompt(self._take_topic_aside(chat_id), turn.sender_open_id, turn.text)
        if aside:
            # 旁白和这一轮的问题之间要有明确的分界。只隔一个空行时，模型会把 @ 它的这一句也当成旁白，回一句「没 @ 我」。
            # 带引用时，把正文里标出当前这一句的标签换成这一个；不带引用时加在问题前面。
            if CURRENT_MESSAGE_MARK in prompt:
                prompt = aside + "\n\n" + prompt.replace(CURRENT_MESSAGE_MARK, ASIDE_END_MARK, 1)
            else:
                prompt = aside + "\n\n" + ASIDE_END_MARK + "\n" + prompt
        restore_bot_open_id(previous_bot)
        if self._superseded(turn) or self._reject_historical(data):
            return False
        label = backend_label(backend_now)
        if not prompt:
            self._reply(data, f"请输入要交给 {label} 的问题，或发送 {self.config.new_chat_command} 重新开始。")
            return False
        if parsed.attachments and not any(item.local_path or item.deferred_ref or item.kind in CLOUD_KINDS for item in parsed.attachments) and not turn.text:
            failed = "；".join(f"{item.error or item.kind} {item.note}".strip() for item in parsed.attachments)
            self._reply(data, f"附件处理失败，没有可交给 {label} 的内容。{failed}")
            return False

        agent_id = None if fresh_agent else str((session or {}).get("agent_id") or "").strip() or None
        if agent_id and self.store.is_forgotten(agent_id):
            self._emit(f"忽略已关闭的旧 Agent {agent_id}，改为新建对话")
            agent_id = None
        if fresh_agent:
            stale = str((session or {}).get("agent_id") or "").strip()
            if stale:
                self.store.rebind(chat_id, stale)
                self._drain_agent_cleanup()
        turn.caps = frozenset(self.perms.caps_for(turn.sender_open_id))
        if "use" not in turn.caps:
            return False
        if (turn.chat_type == "p2p" and getattr(data.event.sender, "sender_type", "") == "user"
                and turn.sender_open_id and not self.store.get_chat_peer(message.chat_id)):
            # 本地恢复的任务可能没有经过本次监听的收信入口。
            self._observe_direct_peer(message.chat_id, turn.sender_open_id, message_id=message.message_id)
        turn.backend = backend_now
        turn.fast = binding.get(f"{turn.backend}_fast", "")
        model_override = self._session_model(session, turn.backend)
        if agent_id and backend_of_agent(agent_id) != turn.backend:
            # 这个群或单聊换了后端。两边的上下文不通，只能新开；另一个后端的模型名也不能带过来。
            self._emit(f"对话 {chat_id} 的后端改为 {turn.backend}，这一轮新开对话")
            self.store.rebind(chat_id, agent_id, clear_model_override=not model_override)
            self._drain_agent_cleanup()
            agent_id = None
            turn.backend_switched = True
        elif (session or {}).get("model_override") and not model_override:
            self.store.upsert(chat_id, clear_model_override=True)
        turn.parsed = parsed
        turn.prompt = prompt
        turn.workspace = workspace
        turn.agent_id = agent_id
        # 对话固定执行。旧记录里的 plan / ask 不再生效，也没有指令能改。
        turn.mode = "agent"
        # 模型：这条对话自己改过的 > 这个群或单聊绑定的 > 全局默认。
        chosen = model_override or binding["model"]
        if turn.backend == "codex":
            chosen = chosen or self.config.codex_model
            turn.effort = binding["effort"] or self.config.codex_effort
        elif turn.backend == "antigravity":
            chosen = chosen or self.config.antigravity_model
            turn.effort = binding["effort"] or self.config.antigravity_effort
        turn.model_override = chosen or None
        turn.inbox = inbox_dir(chat_id)
        turn.outbox = outbox_dir(chat_id)
        if str((self.store.get(chat_id) or {}).get("status") or "") == "已退出":
            return False
        self.store.upsert(
            chat_id,
            chat_type=turn.chat_type,
            workspace=str(workspace),
            status="running",
            last_prompt=turn.text or f"[{message_type}]",
            feishu_chat_id=message.chat_id,
            thread_id=self._conv_thread.get(chat_id) or None,
        )
        self.store.append_turn(chat_id, "user", prompt)
        self._notify_sessions()
        return True

    def _attach_context(
        self,
        data: Any,
        chat_id: str,
        message_id: str,
        parsed: Any,
        *,
        include_history: bool,
        known_ids: set[str] | None = None,
    ) -> Any:
        """补上引用链和附件。合并转发、引用里没下载的附件记进这条对话的历史编号。"""
        if include_history:
            quoted, quote_cursor, links = fetch_quoted_context(
                self._lark_client,
                data,
                self._emit,
                include_history=True,
                allow_message=self._context_filter(data.event.message.chat_id),
            )
            self._absorb_quote_page(
                chat_id,
                message_id,
                quoted,
                links,
                list(quote_cursor.get("ids") or []),
                quote_seed_ids(data, message_id),
            )
            threads = quote_cursor.get("threads")
            self._set_quote_cursor(chat_id, {"threads": threads} if threads else {})
        else:
            quoted = self._drain_quote_page(data, chat_id, message_id, known_ids)
        parsed.quoted, _dropped = prepare_quoted_turns(
            quoted,
            str(getattr(self.config, "bot_name", "") or ""),
        )
        # 判成占位丢掉的那几条也在 quoted 里，一起记下，下次续聊不再请求。
        self._hold_messages(chat_id, [item.message_id for item in quoted] + [message_id])
        parsed.quote_more = self.store.has_pending_messages(chat_id) or bool(self._quote_cursor(chat_id))
        namespace = f"{chat_id}/{self.store.expected_generation(chat_id)}"
        refs = {}
        for quoted in parsed.quoted:
            quoted.text = self._quote_preview(quoted, namespace, refs)
            parsed.attachments.extend(quoted.attachments)
        retries = self.store.pending_media_sources(chat_id)
        def identity(source, kind, key):
            return source, "file" if kind in {"media", "audio"} else kind, key

        retry_keys = {identity(spec["message_id"], spec["kind"], spec["key"]): ref for ref, spec in retries.items()}
        attempted: set[str] = set()
        for item in parsed.attachments:
            source_id = item.source_message_id or message_id
            retry_ref = retry_keys.get(identity(source_id, item.kind, item.key))
            if retry_ref:
                attempted.add(retry_ref)
            elif item.kind in {"merge", "folder", "detail"} or (item.kind in HISTORY_MEDIA_KINDS and source_id != message_id):
                ref = register_source(refs, namespace, source_id, item.kind, item.key, item.name,
                                      resource_message_id=item.resource_message_id)
                item.deferred_ref = ref
        for ref, spec in retries.items():
            if ref in attempted or spec["message_id"] == message_id:
                continue
            parsed.attachments.append(Attachment(kind=spec["kind"], key=spec["key"], name=spec["name"],
                source_message_id=spec["message_id"], resource_message_id=spec.get("resource_message_id", "")))
            attempted.add(ref)
        if refs and not self.store.save_history_refs(chat_id, refs):
            raise RuntimeError("活动对话已变化，未交付旧附件编号。")
        if not parsed.attachments:
            return parsed
        parsed = materialize_attachments(
            self._lark_client,
            chat_id=chat_id,
            message_id=message_id,
            parsed=parsed,
            log=self._emit,
            # 消息里的云文档、表格链接由桥自己去读。发送者没有读飞书文档的权限时不读。
            allow_cloud=self.perms.can(message_sender_open_id(data), "lark_read"),
            allow_message=self._context_filter(data.event.message.chat_id),
        )
        failed_refs = {}
        pending = []
        for item in parsed.attachments:
            if item.kind in HISTORY_MEDIA_KINDS and item.key and item.error:
                ref = register_source(failed_refs, namespace, item.source_message_id or message_id,
                                      item.kind, item.key, item.name, resource_message_id=item.resource_message_id)
                retry_key = identity(item.source_message_id or message_id, item.kind, item.key)
                if item.retryable and retry_key not in retry_keys:
                    pending.append(ref)
                    item.note = "下一条消息时会再尝试一次。"
                else:
                    item.deferred_ref = ref
                    item.note = ""
                item.note += f"可用 download_history_media 打开 {ref}。"
        if failed_refs or attempted:
            with self.store.atomic():
                if failed_refs and not self.store.save_history_refs(chat_id, failed_refs):
                    raise RuntimeError("活动对话已变化，未交付旧附件编号。")
                self.store.update_media_retries(chat_id, attempted=attempted, pending=pending)
        return parsed

    def _turn_context(self, turn: _Turn) -> str:
        feishu_chat = str(turn.data.event.message.chat_id or "")
        if turn.chat_type == "p2p":
            kind = "p2p" if turn.chat_id == feishu_chat else "p2p_topic"
        elif self.group_reply_mode(feishu_chat) == "group" and turn.chat_id == feishu_chat:
            kind = "group"
        else:
            kind = "topic"
        facts = TurnFacts(
            chat_kind=kind,
            sender_open_id=turn.sender_open_id,
            caps=turn.caps,
            role=self.perms.role_of(turn.sender_open_id),
            bot_name=str(getattr(self.config, "bot_name", "") or "").strip(),
            sender_is_bot=turn.sender_is_bot,
            mentions_bots=turn.mentions_bots,
            mode=turn.mode,
            workspace=turn.workspace,
            inbox=turn.inbox,
            outbox=turn.outbox,
        )
        return turn_context(facts, self.config)

    def _send_ask_text(self, data: Any, text: str, mention_open_ids: list[str] | None) -> str:
        """填写卡发不出去时的文字。先带 @ 发富文本；失败再走不带 @ 的回复。"""
        from bridge.feishu.sender import _truncate

        body = _truncate(text)
        try:
            return str(self._send_open_api(data, "post", post_body(body, mention_open_ids=mention_open_ids)) or "")
        except Exception as exc:
            self._emit(f"填写卡文字发送失败，改为不带 @ 的回复: {exc}")
            return self._reply(data, body)

    def _send_ask_card(
        self,
        data: Any,
        card: dict[str, Any],
        fallback: str,
        mention_open_ids: list[str] | None = None,
    ) -> tuple[str, bool]:
        """发出填写卡。文字回退不算卡片，后面不能拿卡片接口去改那条消息。"""
        try:
            message_id = self._send_open_api(
                data,
                "interactive",
                json.dumps(card, ensure_ascii=False),
            )
        except Exception as exc:
            self._emit(f"发送选择卡片失败，改为文字: {exc}")
            return self._send_ask_text(data, fallback or "请直接回复你的选择。", mention_open_ids), False
        message_id = str(message_id or "")
        if message_id:
            return message_id, True
        self._emit("发送选择卡片没有返回消息，改为文字")
        return self._send_ask_text(data, fallback or "请直接回复你的选择。", mention_open_ids), False

    def _run_turn(self, turn: _Turn) -> dict[str, Any] | None:
        """发进度卡片，把这一轮交给当前后端并等结果。交出去之前被新对话或停止取代时返回 None。"""
        data = turn.data
        message = data.event.message
        chat_id = turn.chat_id
        if self._halted(turn):
            # 准备这一轮的时候来了 /stopall。还没发进度卡片，也没交给模型，直接放下。
            self.store.upsert(chat_id, status="idle")
            self._notify_sessions()
            return None
        if turn.replay and chat_id in self._force_topic:
            ack = "已开新话题，正在这个话题里处理…"
        elif turn.replay:
            ack = "已切换，正在新目录里处理刚才的问题…"
        elif turn.queued:
            ack = "开始处理你留下的消息…"
        else:
            ack = handing_ack(turn.backend)
        # 这一轮的卡片发不出去时，不能沿用上一轮那张装着旧回复的卡片。
        self._status_ids.pop(chat_id, None)
        status_id = self._reply_card(
            data,
            status_card(ack, chat_id, running=True),
            quote_user=True,
            running_chat_id=chat_id,
        )
        if status_id:
            self._status_ids[chat_id] = status_id
            progress_hold = self._open_progress_hold(chat_id)
        else:
            progress_hold = {"stopped": False}
        if self._superseded(turn):
            return None
        if self._halted(turn):
            self.store.upsert(chat_id, status="idle")
            self._notify_sessions()
            self._mark_status(
                chat_id, stopped_followup(turn.chat_type), running=False, template="grey", subtitle="已停止"
            )
            return None
        if not self._want_running:
            self._emit(f"监听已停止，取消交给 {backend_label(turn.backend)} message_id={turn.message_id}")
            self.store.upsert(chat_id, status="idle")
            self._notify_sessions()
            return None

        outbox = turn.outbox
        before_outbox = snapshot_outbox(outbox)
        sent_outbox: dict[str, tuple[int, bytes]] = {}
        gate = TurnGate(chat_id)
        turn.gate = gate
        gate.thread_id = self._conv_thread.get(chat_id) or topic_thread(message)
        gate.feishu_chat_id = str(message.chat_id or "")
        gate.sender_open_id = turn.sender_open_id
        gate.chat_type = turn.chat_type
        gate.workspace = turn.workspace
        # 工具里按这一轮的发送者查权限。
        gate.can = lambda cap: cap in turn.caps and self.perms.can(turn.sender_open_id, cap)

        def _show_ask(spec: dict[str, Any], token: str = gate.token) -> None:
            mentions = [str(item) for item in (spec.get("mentions") or []) if str(item or "").startswith("ou_")]
            gate.ask_is_card = True
            try:
                card = ask_card(spec, token, mention_open_ids=mentions)
            except ValueError as exc:
                self._emit(f"布局画不出来，改为文字: {exc}")
                gate.ask_message_id = self._send_ask_text(data, ask_plain_text(spec), mentions)
                gate.ask_is_card = False
                return
            gate.ask_message_id, gate.ask_is_card = self._send_ask_card(
                data, card, ask_plain_text(spec), mention_open_ids=mentions
            )
            if gate.ask_is_card:
                gate.note_ask_card(gate.ask_message_id, spec)

        def _show_plan(spec: dict[str, Any], token: str = gate.token) -> None:
            gate.plan_message_id = self._reply_card(data, plan_card(spec, token))

        def _post(text: str, mention_ids: list[str]) -> str:
            self._send_open_api(data, "post", post_body(text, mention_open_ids=mention_ids))
            return "已发到当前对话。"

        seq = self.store.expected_generation(chat_id)
        callback_closed = threading.Event()

        def fenced(callback):
            def run(*args, **kwargs):
                with self.store.generation(chat_id, seq):
                    if callback_closed.is_set() or self._superseded(turn) or not gate.can("use"):
                        return "这一轮已经结束。"
                    return callback(*args, **kwargs)
            return run

        def check_read_active():
            if (callback_closed.is_set() or gate.stop_event.is_set() or self._superseded(turn) or not gate.can("use")
                    or self.store.current_seq(chat_id) != seq):
                raise RuntimeError("本轮读取已结束。")

        def read_document(args):
            def check():
                check_read_active()
                if "lark_read" not in turn.caps or not self.perms.can(turn.sender_open_id, "lark_read"):
                    raise PermissionError(denied_text("lark_read"))
            result = read_feishu_document(self._lark_client, args, turn.inbox, check)
            check()
            return result

        gate.on_read_document = fenced(read_document)

        gate.on_post = _post
        gate.on_ask = _show_ask
        gate.on_plan = _show_plan
        gate.on_expired = lambda kind, result: self._show_expired(gate, kind, result)
        gate.on_todos = lambda items: on_progress(f"待办 {len(items)} 项")
        reported_notices: set[str] = set()

        def report_notice(notice: str) -> None:
            if notice in reported_notices:
                return
            try:
                self._reply(data, notice)
            except Exception as exc:
                self._emit(f"回传失败说明也没发出去: {exc}")
            else:
                reported_notices.add(notice)

        gate.on_image = lambda path, description: self._push_image(
            data, outbox, before_outbox, sent_outbox, path, description, turn.delivered_files, report_notice
        )
        patch_state = {"retry_after": 0.0}
        turn.started = time.monotonic()
        progress_view: dict[str, Any] = {
            "summary": ack,
            "started": turn.started,
            "purpose": progress_purpose(turn.text),
        }
        if status_id:
            self._progress_views[chat_id] = progress_view

        def show_progress(summary: str) -> None:
            if not status_id or progress_hold.get("stopped"):
                return
            _spec, _picks, form_open = gate.ask_state()
            if progress_should_wait(summary, form_open):
                return
            if time.monotonic() < patch_state["retry_after"]:
                return
            try:
                self._patch_post(
                    status_id,
                    _with_elapsed(summary, turn.started),
                    chat_id=chat_id,
                    running=True,
                    progress_hold=progress_hold,
                )
            except Exception as exc:
                patch_state["retry_after"] = time.monotonic() + PROGRESS_HEARTBEAT_SEC
                self._emit(f"更新进度失败，{int(PROGRESS_HEARTBEAT_SEC)} 秒后再试: {exc}")
            else:
                patch_state["retry_after"] = 0.0

        def on_progress(summary: str) -> None:
            summary = progress_with_purpose(summary, str(progress_view.get("purpose") or ""))
            summary = progress_with_pin(
                summary,
                getattr(gate, "pinned_note", ""),
                str(progress_view.get("summary") or ""),
            )
            progress_view["summary"] = summary
            show_progress(summary)

        def on_running_note(text: str) -> None:
            note = (text or "").strip()[:500]
            if not note:
                return
            gate.pinned_note = note
            on_progress(note)

        gate.on_running_note = on_running_note
        for attr in ("on_ask", "on_plan", "on_post", "on_todos", "on_image", "on_running_note"):
            setattr(gate, attr, fenced(getattr(gate, attr)))

        outbox_state = {"flushed": False}

        def flush_outbox_once() -> None:
            if outbox_state["flushed"]:
                return
            outbox_state["flushed"] = True
            if "send_files" in turn.caps:
                notices = self._flush_outbox(data, outbox, before_outbox, sent_outbox, delivered=turn.delivered_files)
            elif "send_txt" in turn.caps:
                txt_files, excluded = select_txt_outbox_files(outbox, before_outbox)
                notices = []
                if txt_files:
                    notices = self._flush_outbox(data, outbox, before_outbox, sent_outbox, files=txt_files,
                                                 delivered=turn.delivered_files)
                if excluded:
                    self._emit(f"本轮排除了 {len(excluded)} 个非 txt 文件")
                    notices.append(f"有 {len(excluded)} 个文件没有发出。" + _attachment_limit_note(excluded, turn.caps))
            else:
                dropped = drop_new_outbox_files(outbox, before_outbox)
                if dropped:
                    self._emit(f"发送者没有发回文件的权限，已删掉发件箱里这一轮的 {len(dropped)} 个文件")
                    report_notice(f"有 {len(dropped)} 个文件没有发出。" + _attachment_limit_note(dropped, turn.caps))
                return
            for item in notices:
                report_notice(item)

        turn.flush_outbox = flush_outbox_once
        heartbeat_stop = threading.Event()

        def heartbeat() -> None:
            while not heartbeat_stop.wait(PROGRESS_HEARTBEAT_SEC):
                show_progress(str(progress_view["summary"]))

        if status_id:
            threading.Thread(target=heartbeat, name=f"heartbeat_{chat_id[-6:]}", daemon=True).start()

        with self._gate_lock:
            self._gates[chat_id] = gate
        feishu_chat = str(message.chat_id or "")
        sender = turn.sender_open_id
        chat_type = turn.chat_type
        backend_args: dict[str, Any] = {"backend": turn.backend, "caps": turn.caps, "effort": turn.effort}
        if turn.fast:
            backend_args["fast"] = turn.fast
        try:
            # 交给模型前最后看一次。发进度卡片、登记这一轮的工夫里来的 /stop 和 /stopall，后端还不知道有这一轮，取消不到它。
            if self._superseded(turn):
                return None
            if self._halted(turn) or gate.stop_event.is_set() or not self._may_use(data):
                self.store.upsert(chat_id, status="idle")
                self._notify_sessions()
                progress_hold["stopped"] = False
                self._mark_status(
                    chat_id, stopped_followup(turn.chat_type), running=False, template="grey", subtitle="已停止"
                )
                return None
            actions = dict(
                on_progress=on_progress,
                on_bind_workspace=lambda target: self._agent_bind_workspace(chat_id, target),
                on_bind_group_default=lambda target: self._agent_bind_group_default(
                    feishu_chat, chat_type, sender, target
                ),
                on_set_reply_mode=lambda mode: self._agent_set_reply_mode(feishu_chat, chat_type, mode),
                on_open_topic=lambda: self._agent_open_topic(
                    chat_id,
                    feishu_chat,
                    str(message.message_id or ""),
                    str(getattr(message, "thread_id", "") or ""),
                    chat_type,
                ),
                on_read_group_history=lambda limit=200, related=False, resume=False, quotes=False: (
                    self._read_group_history(chat_id, feishu_chat, sender, limit, related, resume, quotes, check_read_active)
                ),
                on_chat_name=lambda: self._current_chat_name(feishu_chat, chat_type),
                on_chat_members=lambda: self._current_chat_members(feishu_chat, chat_type),
                on_get_chat_memory=lambda: self._agent_get_chat_memory(feishu_chat, chat_type),
                on_set_chat_memory=lambda content: self._agent_set_chat_memory(feishu_chat, chat_type, sender, content),
                on_register_user=lambda open_id, role, name: self._agent_register_user(sender, open_id, role, name),
                on_bind_chat_agent=lambda backend, model, effort, **speed: self.bind_chat_agent(
                    feishu_chat, backend=backend, model=model, effort=effort, **speed
                ),
                on_download_history_media=lambda ids: self._download_history_media(chat_id, feishu_chat, ids, check_read_active),
            )
            callbacks = {name: fenced(action) for name, action in actions.items()}
            send_args = dict(
                name=f"Feishu {chat_id[-8:]}",
                workspace=turn.workspace,
                inbox=turn.inbox,
                outbox=turn.outbox,
                image_paths=[item.visual_path or item.local_path for item in turn.parsed.images],
                chat_key=chat_id,
                mode=turn.mode,
                model_id=turn.model_override,
                gate=gate,
                **callbacks,
                # 新对话的第一轮带上这个群的记忆。续聊不再带，模型已经看过。
                preamble=self._turn_context(turn)
                + (self._memory_block(feishu_chat, chat_type) if not turn.agent_id else ""),
                **backend_args,
            )
            result = self.runtime.send(turn.prompt, agent_id=turn.agent_id, **send_args)
            return self._prepare_linked_delivery(turn, result, before_outbox, send_args)
        finally:
            callback_closed.set()
            heartbeat_stop.set()
            # 心跳看 stopped。代数在这之后加一，晚到的「正在继续」写不进最终卡片。
            progress_hold["stopped"] = True
            self._seal_card_epoch(chat_id)
            if self._progress_views.get(chat_id) is progress_view:
                self._progress_views.pop(chat_id, None)
            with self._gate_lock:
                if self._gates.get(chat_id) is gate:
                    self._gates.pop(chat_id, None)

    def _prepare_linked_delivery(
        self, turn: _Turn, result: dict[str, Any], before_outbox: dict, send_args: dict,
    ) -> dict[str, Any]:
        """Allow one same-turn packaging pass when an artifact was linked but never staged."""
        gate = turn.gate
        chat_id = turn.chat_id
        if gate.stop_event.is_set() and not result.get("timed_out"):
            return dict(result, status="cancelled", ok=False)
        reply = str(result.get("result") or "")
        if not delivery_requested(turn.text, reply):
            return result
        feishu_text(reply, turn.referenced_files)
        if (not turn.referenced_files or not turn.caps.intersection({"send_files", "send_txt"})
                or not result.get("ok") or result.get("timed_out") or result.get("status") == "cancelled"
                or not result.get("agent_id") or self._settled_later(turn, result)
                or chat_id in self._pending_new_topic or chat_id in self._pending_rebind):
            return result
        staged = snapshot_outbox(turn.outbox)
        prepared = {
            Path(path).name for path, stamp in staged.items()
            if stamp[0] and before_outbox.get(path) != stamp
        }
        ready = {name.casefold() for name in prepared | turn.delivered_files}
        missing = {name for name in turn.referenced_files if name.casefold() not in ready}
        if "send_files" in turn.caps:
            if not missing:
                return result
            instruction = "将本次任务生成、且用户要求交付的定稿复制到当轮发件箱。"
        else:
            desired_txt = {Path(name).with_suffix(".txt").name.casefold() for name in turn.referenced_files}
            if desired_txt <= ready:
                return result
            instruction = ("以可读 TXT 交付完整正文和数据明细。若多份原件合成一个 TXT，可复用或补全已有成品，"
                           "仅在确认所有原件内容齐全时单行回复「TXT：实际文件名」。用户明确排除 TXT 时只说明限制。")
        if (self._superseded(turn) or self._halted(turn) or gate.stop_event.is_set()
                or not self._want_running or not self._may_use(turn.data)):
            return dict(result, status="cancelled", ok=False)
        # One packaging pass in the same conversation. Never open paths found in Markdown.
        try:
            repair = self.runtime.send(
                "核对原请求。只有用户或本轮流程要求交付的成品才补发；若只是引用资料，直接结束。"
                + instruction
                + "只处理本轮任务自己的成品，引用资料无需发送。不要按回复中的链接取文件。"
                "既有结论和数据不足以生成完整附件时说明原因，不编造。无需重跑、发过程消息或提问。",
                agent_id=result["agent_id"], **(send_args | {"tool_names": (), "image_paths": [], "resume_only": True}),
            )
        except Exception as exc:
            self._emit(f"准备飞书附件失败：{exc}")
            if gate.stop_event.is_set():
                return dict(result, status="cancelled", ok=False)
            return result
        repair_agent = str(repair.get("agent_id") or "")
        if repair_agent and repair_agent != result["agent_id"]:
            self.store.retire_unbound_agent(repair_agent, chat_id)
            self._drain_agent_cleanup()
        if repair.get("status") == "cancelled" or repair.get("timed_out") or gate.stop_event.is_set():
            return dict(result, status="cancelled", ok=False, timed_out=repair.get("timed_out") or "")
        if repair.get("ok") and "send_files" not in turn.caps:
            # A combined TXT can stand in for several formats only with an explicit mapping and receipt.
            for line in str(repair.get("result") or "").splitlines():
                prefix, sep, name = line.strip().replace("：", ":", 1).partition(":")
                if prefix.casefold() == "txt" and sep and name.strip().lower().endswith(".txt"):
                    turn.combined_txt = name.strip().casefold()
                    break
        return result

    def _submitted_form_mode(self, turn: _Turn, result: dict[str, Any] | None, *, failed: bool = False) -> str:
        if self._superseded(turn) or self._reject_historical(turn.data):
            return "stopped"
        if failed:
            return "failed"
        status = str((result or {}).get("status") or "")
        if status == "cancelled":
            return "stopped"
        if not (result or {}).get("ok"):
            return "failed"
        return "done"

    def _patch_submitted_form(self, form: SubmittedForm, generation: int, card: dict[str, Any]) -> str:
        """同一张卡的更新串行。代数已经往后走时，这次等待更新直接丢掉。返回 sent、skipped 或 error:…。"""
        wait_card_ack()
        with form.lock:
            if form.generation != generation or not form.message_id:
                return "skipped"
            try:
                self._patch_card(form.message_id, card)
            except Exception as exc:
                self._emit(f"更新填写卡片失败: {exc}")
                return f"error:{exc}"
        return "sent"

    def _show_waiting_form(self, form: SubmittedForm, seq: int = 0) -> None:
        status = self._patch_submitted_form(
            form, form.wait_generation, waiting_card(form.spec, form.result)
        )
        line = finish_form_submit_log(seq, status)
        if line:
            self._emit(line)

    def _settle_submitted_forms(self, turn: _Turn, mode: str) -> None:
        """模型这轮有了结果，才把等待卡改成最终样子。停掉或失败也离开等待。"""
        gate = turn.gate
        if gate is None:
            return
        forms = list(gate.submitted_forms)
        for form in forms:
            with form.lock:
                form.generation += 1
                generation = form.generation
            if mode == "done":
                card = summary_card(form.spec, form.result, subtitle="已完成")
            elif mode == "stopped":
                card = summary_card(
                    form.spec,
                    form.result,
                    banner="这一轮已停止。",
                    template="grey",
                    subtitle="已停止",
                )
            else:
                card = summary_card(
                    form.spec,
                    form.result,
                    banner="处理失败。",
                    template="red",
                    subtitle="处理失败",
                )
            self._patch_submitted_form(form, generation, card)
        for message_id, spec in gate.timeout_cards():
            try:
                self._patch_card(message_id, timeout_card(spec))
            except Exception as exc:
                self._emit(f"更新填写卡片失败: {exc}")
        self._close_unsubmitted_form(gate, mode)

    def _show_expired(self, gate: TurnGate, kind: str, result: dict[str, Any]) -> None:
        """填写等到超时：马上收成摘要，不必等到这一轮结束。"""
        if str(result.get("outcome") or "") != "skipped" or kind != "ask":
            return
        if not gate.ask_is_card or not gate.ask_message_id:
            return
        spec = gate._spec if isinstance(gate._spec, dict) else {}
        gate.note_timeout_card(gate.ask_message_id, spec)
        try:
            self._patch_card(gate.ask_message_id, timeout_card(spec))
        except Exception as exc:
            self._emit(f"更新填写卡片失败: {exc}")

    def _close_unsubmitted_form(self, gate: TurnGate, mode: str) -> None:
        """没提交的表单在这轮结束后不再留着按钮。"""
        if mode == "stopped":
            banner, template, subtitle = "这一轮已停止。", "grey", "已停止"
        elif mode == "failed":
            banner, template, subtitle = "处理失败。", "red", "处理失败"
        else:
            banner, template, subtitle = "这轮问题已经结束。", "grey", "已结束"
        for message_id, spec in gate.unsubmitted_cards():
            try:
                self._patch_card(
                    message_id,
                    closed_card(spec, banner, template=template, subtitle=subtitle),
                )
            except Exception as exc:
                self._emit(f"更新填写卡片失败: {exc}")

    def _form_answered_at(self, turn: _Turn) -> float | None:
        gate = turn.gate
        if gate is None:
            return None
        return getattr(gate, "form_answered_at", None)

    def _settled_later(self, turn: _Turn, result: dict[str, Any]) -> bool:
        """点了「我再想想」并且这一轮正常结束。停止、超时、处理失败都不走这条。"""
        gate = turn.gate
        if gate is None or not result.get("ok"):
            return False
        if str(result.get("status") or "") == "cancelled":
            return False
        if str(result.get("timed_out") or "").strip():
            return False
        return str(gate.public_result().get("outcome") or "") == "later"

    def _finish_later(
        self,
        turn: _Turn,
        reply_text: str,
        chat_id: str,
        status_id: str,
        data: Any,
    ) -> None:
        """暂缓操作时更新进度卡。卡片没有、改不上或正文超长时，才走原来的另发。"""
        wrote = False
        if status_id and len(reply_text) <= RESULT_CARD_CHARS:
            wrote = self._mark_status(
                chat_id,
                reply_text,
                running=False,
                limit=RESULT_CARD_CHARS,
                template="grey",
                subtitle="已暂缓",
            )
        if wrote:
            return
        waited = notify_wait_seconds(
            form_answered_at=self._form_answered_at(turn),
            now=time.monotonic(),
            received_mono=getattr(data, "_received_mono", None),
            turn_seconds=time.monotonic() - turn.started,
        )
        include_sender = should_mention(
            long_wait=waited >= DONE_NOTIFY_AFTER_SEC,
            stopped=False,
            timed_out=False,
            chat_type=turn.chat_type,
        )
        mention_ids = (
            reply_mention_ids(
                turn.sender_open_id,
                getattr(turn.gate, "reply_mentions", None) or [],
                include_sender=True,
            )
            if include_sender
            else []
        )
        sent = self._deliver_text(data, reply_text, mention_open_ids=mention_ids)
        if sent:
            self._mark_status(
                chat_id,
                "这一轮已完成，回复在下面。",
                running=False,
                template="green",
                subtitle="已完成",
            )
            return
        self._mark_status(chat_id, reply_text[:1500] or "结果没有发出去。", running=False, limit=1500)
        self._emit(f"结果未能发到会话 chat_id={chat_id} 字数={len(reply_text)}")

    def _finish_turn(self, turn: _Turn, result: dict[str, Any]) -> None:
        """写下这一轮的结果并发回飞书。这一轮里换了目录或要开话题时，转去那边接着处理。"""
        data = turn.data
        message = data.event.message
        chat_id = turn.chat_id
        self._settle_submitted_forms(turn, self._submitted_form_mode(turn, result))
        self._seal_card_epoch(chat_id)
        if self._pending_rebind.get(chat_id) and (self._superseded(turn) or self._reject_historical(data)):
            self._pending_rebind.pop(chat_id, None)
        # 先取走这一轮记下的消息。作废的一轮直接丢掉，不能留给新对话的下一轮。
        held_ids = self._pop_held_messages(chat_id)
        aside_lines = self._pop_taken_aside(chat_id)
        if self._superseded(turn) or (turn.initial_binding is not None and self.store.bound_agent(chat_id) != turn.initial_binding):
            self._pending_new_topic.pop(chat_id, None)
            fresh_id = str(result.get("agent_id") or "")
            self.store.retire_unbound_agent(fresh_id, chat_id)
            self._drain_agent_cleanup()
            return
        if self._reject_historical(data):
            self._pending_rebind.pop(chat_id, None)
            self._pending_new_topic.pop(chat_id, None)
            self._emit(f"新对话已开始，取消回写更早的消息 {turn.message_id}")
            return
        pending_root = self._pending_new_topic.pop(chat_id, None)
        accepted = bool(pending_root or should_commit_delivery(result, turn.parsed))
        settled_ids = self.store.settle_delivery(chat_id, held_ids, aside_lines, accepted)
        turn.committed = accepted
        if pending_root:
            # A redirected task prepares its deliverables in the destination turn.
            self._commit_staged_outbound(chat_id)
            self._spawn_topic_from_group(data, chat_id, pending_root, turn.text)
            return
        pending_workspace = self._pending_rebind.pop(chat_id, None)
        if pending_workspace:
            self._commit_staged_outbound(chat_id)
            try:
                self._settle_agent_rebind(
                    chat_id,
                    data,
                    pending_workspace,
                    str(result.get("agent_id") or ""),
                    turn.chat_type,
                    turn.text,
                )
            except Exception as exc:
                self._reply(data, f"切换失败：{exc}")
            return

        timed_out = str(result.get("timed_out") or "")
        stopped = (str(result.get("status") or "") == "cancelled"
                   or bool(getattr(turn.gate, "stop_event", None) and turn.gate.stop_event.is_set()))
        settled_later = self._settled_later(turn, result)
        raw_result = feishu_text(str(result.get("result") or "")).strip()
        if settled_later:
            reply_text = raw_result or "已暂缓。"
        else:
            reply_text = raw_result or f"{backend_label(turn.backend)} 没有返回文本。"
        if timed_out:
            reply_text = reply_text.rstrip() + "\n\n" + stopped_followup(turn.chat_type, timed_out=timed_out)
        elif stopped:
            reply_text = reply_text.rstrip() + "\n\n" + stopped_followup(turn.chat_type)
        if turn.agent_id and result.get("created"):
            reply_text = (
                reply_text.rstrip()
                + "\n\n（之前的对话没能接上，这一轮按新对话处理，之前的上下文没有带上。）"
            )
        new_agent = str(result.get("agent_id") or "")
        closed = str((self.store.get(chat_id) or {}).get("status") or "") == "已退出"
        # /newchat 在这把锁里换代，之后才退役旧一代。这里在同一把锁里再看一次并写入：
        # 要么写进还没退役的旧一代（随后一起退役），要么看到已经换代、不写。
        # 不这样做，/newchat 落在开头那次判断之后时，旧对话号会被写进新的一代，下一句接着旧上下文。
        with self._lane_lock:
            late = self._superseded(turn) or (turn.initial_binding is not None and self.store.bound_agent(chat_id) != turn.initial_binding)
            if not late:
                self.store.upsert(
                    chat_id,
                    chat_type=turn.chat_type,
                    agent_id=result.get("agent_id"),
                    workspace=result.get("workspace") or str(turn.workspace),
                    status="已退出" if closed else ("idle" if result.get("ok") or stopped else "error"),
                    last_prompt=turn.text,
                    last_result=reply_text[:500],
                    feishu_chat_id=message.chat_id,
                    thread_id=None if closed else (self._conv_thread.get(chat_id) or None),
                    clear_thread_id=closed,
                )
        if late:
            self.store.retire_unbound_agent(new_agent, chat_id)
            self._drain_agent_cleanup()
            return
        agent_changed = bool(turn.agent_id) and bool(new_agent) and (
            result.get("created") or new_agent != turn.agent_id
        )
        if agent_changed:
            self.store.replace_delivered_messages(chat_id, settled_ids)
        if not stopped or timed_out:
            turn.flush_outbox()
            if turn.delivered_files:
                shown_files = [feishu_file_name(Path(n)) if Path(n).suffix.lower() in DOC_EXTS else n
                               for n in sorted(turn.delivered_files)]
                reply_text += "\n\n已发送附件：" + "、".join(shown_files)
            delivered = {name.casefold() for name in turn.delivered_files}
            missing = []
            for name in sorted(turn.referenced_files):
                if name.casefold() in delivered:
                    continue
                if "send_files" not in turn.caps and Path(name).suffix.lower() != ".txt":
                    if turn.combined_txt in delivered or Path(name).with_suffix(".txt").name.casefold() in delivered:
                        continue
                missing.append(name)
            if missing:
                reply_text += "\n\n未发送为附件：" + "、".join(missing) + "。" + _attachment_limit_note(missing, turn.caps)
        self.store.append_turn(chat_id, "assistant", reply_text, backend=turn.backend)
        self._notify_sessions()
        status_id = self._status_ids.get(chat_id) or ""
        if status_id:
            self.store.note_delivered_messages(chat_id, [status_id])
        waited = notify_wait_seconds(
            form_answered_at=self._form_answered_at(turn),
            now=time.monotonic(),
            received_mono=getattr(data, "_received_mono", None),
            turn_seconds=time.monotonic() - turn.started,
        )
        long_wait = waited >= DONE_NOTIFY_AFTER_SEC
        include_sender = should_mention(
            long_wait=long_wait, stopped=stopped, timed_out=bool(timed_out), chat_type=turn.chat_type
        )
        ok = bool(result.get("ok"))
        notify_named = (
            ok and not stopped and not timed_out and turn.chat_type == "group"
            and getattr(turn.gate, "notify_reply_mentions", False)
        )
        mention_ids = (
            reply_mention_ids(
                turn.sender_open_id,
                getattr(turn.gate, "reply_mentions", None) or [],
                include_sender=include_sender and not notify_named,
            )
            if include_sender or notify_named
            else []
        )

        def progress_header(*, stopped_card: bool) -> tuple[str, str]:
            if stopped_card:
                return "grey", "已停止"
            if settled_later:
                return "grey", "已暂缓"
            if ok:
                return "green", "已完成"
            return "red", "处理失败"

        if stopped and not str(timed_out or "").strip():
            template, subtitle = progress_header(stopped_card=True)
            self._mark_status(
                chat_id,
                stopped_followup(turn.chat_type),
                running=False,
                template=template,
                subtitle=subtitle,
            )
            self._commit_staged_outbound(chat_id)
            return
        self._commit_staged_outbound(chat_id)
        if settled_later and not notify_named:
            self._finish_later(turn, reply_text, chat_id, status_id, data)
            self._commit_staged_outbound(chat_id)
            return
        if not notify_named and result_goes_to_card(
            has_card=bool(status_id), stopped=stopped, long_wait=long_wait, length=len(reply_text)
        ):
            template, subtitle = progress_header(stopped_card=False)
            try:
                self._patch_post(
                    status_id,
                    reply_text,
                    chat_id=chat_id,
                    running=False,
                    limit=RESULT_CARD_CHARS,
                    template=template,
                    subtitle=subtitle,
                )
                sent = True
            except Exception as exc:
                self._emit(f"结果写进卡片失败，改为另发一条: {exc}")
                sent = self._deliver_text(data, reply_text)
                if sent:
                    self._mark_status(
                        chat_id,
                        "这一轮已完成，回复在下面。",
                        running=False,
                        template=template,
                        subtitle=subtitle,
                    )
        else:
            if notify_named:
                sent = self._deliver_text(data, reply_text, mention_open_ids=mention_ids, require_original_reply=True)
            else:
                sent = self._deliver_text(data, reply_text, mention_open_ids=mention_ids)
            if sent:
                if stopped:
                    template, subtitle = progress_header(stopped_card=True)
                    follow = "这一轮已停止，回复在下面。"
                else:
                    template, subtitle = progress_header(stopped_card=False)
                    follow = "这一轮已暂缓，回复在下面。" if settled_later else "这一轮已完成，回复在下面。"
                self._mark_status(
                    chat_id,
                    follow,
                    running=False,
                    template=template,
                    subtitle=subtitle,
                )
        if not sent:
            if notify_named:
                reply_text = "原位置的结果和 @ 送达未确认。\n" + reply_text
                self._mark_status(chat_id, reply_text[:1500], running=False, limit=1500, template="grey",
                                  subtitle="已暂缓" if settled_later else "送达未确认")
            else:
                self._mark_status(chat_id, reply_text[:1500] or "结果没有发出去。", running=False, limit=1500)
            self._emit(f"结果未能发到会话 chat_id={chat_id} 字数={len(reply_text)}")
        self._commit_staged_outbound(chat_id)

    def _fail_turn(self, turn: _Turn, exc: Exception) -> None:
        data = turn.data
        chat_id = turn.chat_id
        if self._superseded(turn) or self._reject_historical(data):
            return
        self._settle_submitted_forms(turn, self._submitted_form_mode(turn, None, failed=True))
        self._seal_card_epoch(chat_id)
        if not (self._superseded(turn) or self._reject_historical(data)):
            turn.flush_outbox()
        self._commit_staged_outbound(chat_id)
        pending_root = self._pending_new_topic.pop(chat_id, None)
        if pending_root:
            try:
                self._spawn_topic_from_group(data, chat_id, pending_root, turn.text)
            except Exception as topic_exc:
                self._emit(f"开新话题失败: {topic_exc}")
                self._reply(data, f"开新话题失败：{topic_exc}")
            self._commit_staged_outbound(chat_id)
            return
        pending_workspace = self._pending_rebind.pop(chat_id, None)
        if pending_workspace:
            try:
                self._settle_agent_rebind(
                    chat_id,
                    data,
                    pending_workspace,
                    str(turn.agent_id or ""),
                    turn.chat_type,
                    turn.text,
                    interrupted=True,
                )
            except Exception as bind_exc:
                self._emit(f"切换工作区失败: {bind_exc}")
                self._reply(data, f"切换失败：{bind_exc}")
            self._commit_staged_outbound(chat_id)
            return
        self._emit(f"处理消息失败 chat_id={chat_id} message_id={turn.message_id}: {exc}")
        with self.store.generation(chat_id, self.store.expected_generation(chat_id)):
            self.store.upsert(chat_id, chat_type=turn.chat_type, status="error")
        self._notify_sessions()
        # 进度卡片还在时，失败只改这张卡。卡片没发出去或改不上，才另发一条。
        failure = f"处理失败: {exc}"
        if self._mark_status(chat_id, failure, running=False, limit=1500, template="red", subtitle="处理失败"):
            self._commit_staged_outbound(chat_id)
            return
        try:
            self._reply(data, failure)
        except Exception as reply_exc:
            self._emit(f"回飞书也失败: {reply_exc}")
        self._commit_staged_outbound(chat_id)
