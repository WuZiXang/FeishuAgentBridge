from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bridge.config import (
    ANTIGRAVITY_EFFORTS,
    backend_of_agent,
    normalize_backend,
    normalize_codex_fast,
    normalize_fast,
    write_text_atomic,
)
from bridge.paths import DATA_DIR
from bridge.conversations import Conversations, LEDGERS, encode, initialize

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_FORGOTTEN_FILE = "forgotten_agent_ids.json"
_PUBLIC_SKIP = {"lifecycle", "closed_at", "history_catalog", "pending_media_refs"}
# 已交付的编号不裁掉。待交付另记，没交出去之前不能丢。


def _now_iso(*, timespec="seconds") -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec=timespec)


def _file_stem(chat_id: str) -> str:
    stem = _SAFE_NAME.sub("_", (chat_id or "").strip())
    if not stem or stem in {".", "..", _FORGOTTEN_FILE.removesuffix(".json")}:
        raise ValueError(f"无效的对话编号: {chat_id}")
    return stem


class SessionStore:
    """活动会话按需查询。关闭后的正文只在查看本地历史时读取。"""

    def __init__(self, data_dir: Path | None = None) -> None:
        root = Path(data_dir or DATA_DIR)
        if (root / ".session-migration").exists():
            raise RuntimeError("会话迁移尚未完成，请先继续离线迁移")
        directory = root / "conversations"
        if not directory.exists():
            if any((root / "sessions").glob("*.json")) or data_dir is None:
                raise RuntimeError("请先运行 tools/migrate_sessions.py 初始化或迁移会话目录")
            root.mkdir(parents=True, exist_ok=True)
            initialize(directory)
        self._db = Conversations(directory)
        self._lock = self._db.lock
        self.archive_revision = 0
        self._scope = ContextVar("session_generation", default=None)
        self._groups_dir = root / "groups"
        self._groups = {}
        self.load()

    def load(self) -> None:
        with self._lock:
            self._groups_dir.mkdir(parents=True, exist_ok=True)
            self._groups.clear()
            for path in self._groups_dir.glob("*.json"):
                item = _read_doc(path)
                key = str(item.get("chat_id") or path.stem)
                self._groups[key] = _normalize_group(item)

    def close(self):
        with self._lock:
            self._db.conn.close()

    @contextmanager
    def generation(self, chat_id, seq):
        """Fence all writes issued by a turn, including nested delivery operations."""
        token = self._scope.set([chat_id, seq, None])
        try:
            yield
        finally:
            self._scope.reset(token)

    @contextmanager
    def turn_scope(self, chat_id):
        """Only a new input may allocate a generation, and only once during this turn."""
        with self._lock:
            maximum = self._last_seq(chat_id)
            binding = [chat_id, self.current_seq(chat_id), maximum]
        token = self._scope.set(binding)
        try:
            yield
        finally:
            self._scope.reset(token)

    def _last_seq(self, chat_id):
        row = self._db.conn.execute("SELECT max_seq FROM registry WHERE chat_id=?", (chat_id,)).fetchone()
        return row[0] if row else 0

    def is_stale(self, chat_id):
        with self._lock:
            expected = self._expected(chat_id)
            if expected is None:
                return False
            if self.current_seq(chat_id) != expected:
                return True
            admitted_max = self._scope.get()[2]
            return expected == 0 and admitted_max is not None and admitted_max != self._last_seq(chat_id)

    @contextmanager
    def atomic(self):
        with self._db.write():
            yield

    def _expected(self, chat_id):
        scope = self._scope.get()
        return scope[1] if scope and scope[0] == chat_id else None

    def _read(self, chat_id, *ledgers, turns=False):
        return self._db.read(chat_id, ledgers, turns=turns, seq=self._expected(chat_id))

    def expected_generation(self, chat_id):
        expected = self._expected(chat_id)
        return self.current_seq(chat_id) if expected is None else expected

    def current_seq(self, chat_id):
        with self._lock:
            row = self._db.conn.execute("SELECT seq FROM active WHERE chat_id=?", (chat_id,)).fetchone()
            return row[0] if row else 0

    def count(self):
        with self._lock:
            return self._db.conn.execute("SELECT count(*) FROM active").fetchone()[0]

    def list_sessions(self, *, latest_chat_first=False, newest_opened_first=False):
        with self._lock:
            return self._db.summaries(latest_chat_first=latest_chat_first, newest_opened_first=newest_opened_first)

    def list_p2p_chat_ids(self):
        with self._lock:
            return [r[0] for r in self._db.conn.execute("SELECT DISTINCT peer FROM registry WHERE peer IS NOT NULL ORDER BY peer")]

    def known_direct_chats(self):
        """包括已经关闭的单聊，以及已收到进入事件、尚未发消息的单聊。"""
        with self._lock:
            chats = dict.fromkeys(self.list_p2p_chat_ids(), "")
            chats.update((chat, row["peer"]) for chat, row in self._groups.items() if row.get("peer"))
            return chats

    def get(self, chat_id):
        with self._lock:
            item = self._read(chat_id, *LEDGERS, turns=True)
            return _public(item) if item is not None else None

    def history_page(self, number=1, *, size=50):
        return self._db.history_page(number, size=size)

    def history_detail(self, chat_id, seq):
        return self._db.history_detail(chat_id, seq)

    def upsert(
        self,
        chat_id: str,
        *,
        chat_type: str | None = None,
        agent_id: str | None = None,
        workspace: str | None = None,
        status: str | None = None,
        last_prompt: str | None = None,
        last_result: str | None = None,
        mode: str | None = None,
        model_override: str | None = None,
        model_backend: str | None = None,
        clear_model_override: bool = False,
        clear_agent: bool = False,
        thread_id: str | None = None,
        clear_thread_id: bool = False,
        feishu_chat_id: str | None = None,
        backend: str | None = None,
        external_label: str | None = None,
        external_model: str | None = None,
        external_effort: str | None = None,
    ) -> dict[str, Any]:
        if not chat_id or not chat_id.strip():
            raise ValueError("没有对话编号")
        with self._db.write() as conn:
            now = _now_iso()
            generation = self._read(chat_id)
            if generation is None:
                maximum = self._last_seq(chat_id)
                expected = self._expected(chat_id)
                if expected is not None and (expected != 0 or self._scope.get()[2] is None or self.is_stale(chat_id)):
                    return {}
                generation = _blank_generation(chat_id, maximum + 1, now)
                self._db.create(generation)
                if expected == 0:
                    self._scope.get()[1] = generation["seq"]
            generation["updated_at"] = now
            if chat_type is not None:
                generation["chat_type"] = chat_type
            previous_agent = str(generation.get("agent_id") or "").strip()
            new_agent = previous_agent if agent_id is None else str(agent_id).strip()
            if new_agent and new_agent != previous_agent and self.is_forgotten(new_agent):
                raise ValueError("不能重新绑定已失效的 Agent")
            if previous_agent and (clear_agent or new_agent != previous_agent) and conn.execute(
                "SELECT 1 FROM turns WHERE chat_id=? LIMIT 1", (chat_id,)
            ).fetchone():
                # 当前后端的原文只能覆盖自己的会话，先前的飞书问答还在 turns 里。
                generation["has_prior_agent_turns"] = True
            if clear_agent:
                generation["agent_id"] = None
                generation["delivered_message_ids"] = []
            elif agent_id is not None:
                if previous_agent and new_agent and previous_agent != new_agent:
                    generation["delivered_message_ids"] = []
                    generation["inflight_message_ids"] = []
                generation["agent_id"] = new_agent
            if workspace is not None:
                generation["workspace"] = workspace
            if status is not None:
                generation["status"] = status
            if last_prompt is not None:
                generation["last_prompt"] = last_prompt
            if last_result is not None:
                generation["last_result"] = last_result
            if mode is not None:
                generation["mode"] = mode
            if clear_model_override:
                generation["model_override"] = ""
                generation.pop("model_backend", None)
            elif model_override is not None:
                generation["model_override"] = model_override
                generation["model_backend"] = model_backend or ""
            if clear_thread_id:
                generation["thread_id"] = ""
            elif thread_id:
                generation["thread_id"] = thread_id
            if feishu_chat_id:
                generation["feishu_chat_id"] = feishu_chat_id
            if backend is not None:
                generation["backend"] = backend
            if external_label is not None:
                generation["external_label"] = external_label
            if external_model is not None:
                generation["external_model"] = external_model
            if external_effort is not None:
                generation["external_effort"] = external_effort
            self._db.save(generation)
            return self.get(chat_id) or {}

    def append_turn(self, chat_id: str, role: str, text: str, *, backend: str = "", external_mode: str = "") -> None:
        with self._db.write() as conn:
            generation = self._read(chat_id)
            if generation is None:
                return
            item = {"role": role, "text": (text or "")[:80000], "at": _now_iso(timespec="milliseconds")}
            if role == "assistant" and backend:
                item["backend"] = backend
            if role == "user" and external_mode:
                item["external_mode"] = external_mode
            key = (chat_id, generation["seq"])
            position = conn.execute("SELECT coalesce(max(position),-1)+1 FROM turns WHERE chat_id=? AND seq=?", key).fetchone()[0]
            conn.execute("INSERT INTO turns VALUES (?,?,?,?)", (*key, position, encode(item)))
            conn.execute("DELETE FROM turns WHERE chat_id=? AND seq=? AND position<=?", (*key, position-200))
            generation["turns"] = []
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def add_pending_aside(self, chat_id: str, line: str, *, limit: int = 80) -> None:
        """话题里没 @ 的留言，等下次 @ 机器人时一起交给 Cursor。跟着当前这一代走，开新对话自然清空。"""
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return
            pending = generation.get("pending_aside")
            if not isinstance(pending, list):
                pending = []
            pending.append((line or "")[:4000])
            generation["pending_aside"] = pending[-limit:]
            self._db.save(generation)

    def delivered_message_ids(self, chat_id: str) -> set[str]:
        """当前一代已经交给这个 Agent 的飞书消息编号。旧文件没有这个字段时是空集。"""
        with self._lock:
            generation = self._read(chat_id, "delivered_message_ids")
            if generation is None:
                return set()
            return set(_delivered_list(generation))

    def note_delivered_messages(self, chat_id: str, message_ids: Any) -> None:
        """模型已经收下的编号。不裁掉，避免最旧的话题根过一阵又被拉回来。"""
        self.commit_delivered_messages(chat_id, message_ids)

    def commit_delivered_messages(self, chat_id: str, message_ids: Any) -> None:
        """发送成功后销账。这些编号离开待交付和在途。"""
        with self._db.write():
            generation = self._read(chat_id, "delivered_message_ids", "pending_message_ids", "inflight_message_ids")
            if generation is None:
                return
            accepted = _message_id_list(message_ids)
            if not accepted:
                return
            current = _delivered_list(generation)
            for item in accepted:
                if item in current:
                    current.remove(item)
                current.append(item)
            generation["delivered_message_ids"] = current
            generation["pending_message_ids"] = [
                item for item in _pending_list(generation) if item not in accepted
            ]
            generation["inflight_message_ids"] = [
                item for item in _id_field(generation, "inflight_message_ids") if item not in accepted
            ]
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def settle_delivery(self, chat_id, held, aside, accepted):
        """Acknowledge sent cards and either consume or restore the input, in one commit."""
        with self.atomic():
            outbound = self.take_outbound_messages(chat_id)
            cards = [item for item in outbound if item not in held]
            settled = list(held) + cards if accepted else cards
            if not accepted:
                self.restore_pending_messages(chat_id, held)
                self.restore_pending_aside(chat_id, aside)
            self.commit_delivered_messages(chat_id, settled)
            return settled

    def replace_delivered_messages(self, chat_id: str, message_ids: Any) -> None:
        """换成新 Agent 之后，已交付只留这一轮真正带上的编号。待交付的后半段还留着。"""
        with self._db.write():
            generation = self._read(chat_id, "delivered_message_ids", "pending_message_ids", "inflight_message_ids")
            if generation is None:
                return
            accepted = _message_id_list(message_ids)
            generation["delivered_message_ids"] = accepted
            generation["pending_message_ids"] = [
                item for item in _pending_list(generation) if item not in accepted
            ]
            generation["inflight_message_ids"] = []
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def clear_delivered_messages(self, chat_id: str, *, keep_pending: bool = False) -> None:
        """新开一轮 Cursor 对话时清已交付。没读到、文件没落下的待交付默认留着。"""
        with self._db.write():
            generation = self._read(chat_id, "delivered_message_ids", "pending_message_ids", "inflight_message_ids", "outbound_message_ids")
            if generation is None:
                return
            generation["delivered_message_ids"] = []
            if not keep_pending:
                generation["pending_message_ids"] = []
                generation.pop("history_catalog", None)
                generation.pop("pending_media_refs", None)
            generation["inflight_message_ids"] = []
            generation["outbound_message_ids"] = []
            generation["message_links"] = {}
            generation["history_cursor"] = {}
            generation["quote_cursor"] = {}
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def enqueue_pending_messages(self, chat_id: str, message_ids: Any) -> None:
        """知道有这条消息、正文还没交给当前 Agent。已交付和已在队列里的不重复排。"""
        with self._db.write():
            generation = self._read(chat_id, "delivered_message_ids", "pending_message_ids")
            if generation is None:
                return
            delivered = set(_delivered_list(generation))
            pending = _pending_list(generation)
            changed = False
            for item in _message_id_list(message_ids):
                if item in delivered or item in pending:
                    continue
                pending.append(item)
                changed = True
            if not changed:
                return
            generation["pending_message_ids"] = pending
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def has_pending_messages(self, chat_id: str) -> bool:
        with self._lock:
            generation = self._read(chat_id, "pending_message_ids")
            if generation is None:
                return False
            return bool(_pending_list(generation))

    def take_pending_messages(self, chat_id: str, limit: int) -> list[str]:
        """取出一页。编号改记在途，发送成功才销账，失败或中断会回到队首。"""
        with self._db.write():
            generation = self._read(chat_id, "pending_message_ids", "inflight_message_ids")
            if generation is None:
                return []
            pending = _pending_list(generation)
            page = pending[: max(0, limit)]
            if not page:
                return []
            generation["pending_message_ids"] = pending[len(page) :]
            generation["inflight_message_ids"] = list(dict.fromkeys(_id_field(generation, "inflight_message_ids") + page))
            generation["updated_at"] = _now_iso()
            self._db.save(generation)
            return page

    def mark_inflight_messages(self, chat_id: str, message_ids: Any) -> None:
        with self._db.write():
            generation = self._read(chat_id, "inflight_message_ids")
            if generation is None:
                return
            generation["inflight_message_ids"] = list(dict.fromkeys(_id_field(generation, "inflight_message_ids") + _message_id_list(message_ids)))
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def requeue_inflight_messages(self, chat_id: str) -> None:
        """上一轮取出后没销账的编号放回队首。"""
        with self._db.write():
            generation = self._read(chat_id, "delivered_message_ids", "pending_message_ids", "inflight_message_ids", "outbound_message_ids")
            if generation is None:
                return
            inflight = _id_field(generation, "inflight_message_ids")
            outbound = _id_field(generation, "outbound_message_ids")
            if not inflight and not outbound:
                return
            generation["inflight_message_ids"] = []
            generation["outbound_message_ids"] = []
            delivered = set(_delivered_list(generation))
            pending = _pending_list(generation)
            front = [item for item in inflight + outbound if item not in delivered and item not in pending]
            generation["pending_message_ids"] = front + pending
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def restore_pending_messages(self, chat_id: str, message_ids: Any) -> None:
        with self._db.write():
            generation = self._read(chat_id, "delivered_message_ids", "pending_message_ids", "inflight_message_ids")
            if generation is None:
                return
            delivered = set(_delivered_list(generation))
            pending = _pending_list(generation)
            front = [
                item
                for item in _message_id_list(message_ids)
                if item not in delivered and item not in pending
            ]
            generation["pending_message_ids"] = front + pending
            generation["inflight_message_ids"] = [
                item for item in _id_field(generation, "inflight_message_ids") if item not in front
            ]
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def remember_message_links(self, chat_id: str, links: dict[str, list[str]] | None) -> None:
        """第一次取到某条消息时记下它指向的编号。之后跳过正文，仍能把这些编号排进待交付。"""
        if not links:
            return
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return
            current = _link_map(generation)
            changed = False
            for key, values in links.items():
                mid = str(key or "").strip()
                if not mid:
                    continue
                bucket = current.setdefault(mid, [])
                for item in _message_id_list(values):
                    if item != mid and item not in bucket:
                        bucket.append(item)
                        changed = True
            if not changed:
                return
            generation["message_links"] = current
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def message_links(self, chat_id: str, message_id: str) -> list[str]:
        with self._lock:
            generation = self._read(chat_id)
            if generation is None:
                return []
            return list(_link_map(generation).get(str(message_id or "").strip(), []))

    def stage_outbound_message(self, chat_id: str, message_id: str) -> None:
        text = str(message_id or "").strip()
        if not text:
            return
        with self._db.write():
            generation = self._read(chat_id, "delivered_message_ids", "outbound_message_ids")
            if generation is None:
                return
            if text in _delivered_list(generation):
                return
            current = _id_field(generation, "outbound_message_ids")
            if text in current:
                return
            current.append(text)
            generation["outbound_message_ids"] = current
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def take_outbound_messages(self, chat_id: str) -> list[str]:
        with self._db.write():
            generation = self._read(chat_id, "outbound_message_ids")
            if generation is None:
                return []
            current = _id_field(generation, "outbound_message_ids")
            if not current:
                return []
            generation["outbound_message_ids"] = []
            generation["updated_at"] = _now_iso()
            self._db.save(generation)
            return current

    def history_catalog(self, chat_id: str) -> dict:
        with self._lock:
            return dict((self._read(chat_id) or {}).get("history_catalog") or {})

    def save_history_refs(self, chat_id, refs, *, previous_cursor=None, next_cursor=None):
        """Merge independently located sources. Reject late pages after navigation or a new generation."""
        with self._db.write():
            generation = self._read(chat_id)
            if not generation:
                return False
            if previous_cursor is not None and (generation.get("history_cursor") or {}) != previous_cursor:
                return False
            catalog = generation.setdefault("history_catalog", {})
            for ref, spec in refs.items():
                if ref in catalog and catalog[ref] != spec:
                    raise ValueError("历史附件编号冲突，请重新读取。")
                catalog[ref] = spec
            if next_cursor is not None:
                generation["history_cursor"] = next_cursor
            self._db.save(generation)
            return True

    def pending_media_sources(self, chat_id: str) -> dict[str, dict]:
        with self._lock:
            generation = self._read(chat_id) or {}
            catalog = generation.get("history_catalog") or {}
            return {ref: catalog[ref] for ref in generation.get("pending_media_refs") or [] if ref in catalog}

    def update_media_retries(self, chat_id: str, *, attempted: set[str], pending: list[str]) -> None:
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return
            remaining = [ref for ref in generation.get("pending_media_refs") or [] if ref not in attempted]
            generation["pending_media_refs"] = list(dict.fromkeys(remaining + pending))
            self._db.save(generation)

    def history_cursor(self, chat_id: str) -> dict[str, Any]:
        with self._lock:
            generation = self._read(chat_id)
            raw = (generation or {}).get("history_cursor")
            return dict(raw) if isinstance(raw, dict) else {}

    def set_history_cursor(self, chat_id: str, cursor: dict[str, Any] | None) -> None:
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return
            generation["history_cursor"] = dict(cursor or {})
            generation["updated_at"] = _now_iso()
            self._db.save(generation)

    def quote_cursor(self, chat_id: str) -> dict[str, Any]:
        """新对话第一句没拉完的话题分页。跟着这一代走，重启后还在。"""
        with self._lock:
            generation = self._read(chat_id)
            raw = (generation or {}).get("quote_cursor")
            return dict(raw) if isinstance(raw, dict) else {}

    def set_quote_cursor(self, chat_id: str, cursor: dict[str, Any] | None) -> None:
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return
            value = dict(cursor or {})
            if (generation.get("quote_cursor") or {}) == value:
                return
            generation["quote_cursor"] = value
            self._db.save(generation)

    def take_pending_aside(self, chat_id: str) -> list[str]:
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return []
            pending = generation.pop("pending_aside", None)
            if pending is None:
                return []
            self._db.save(generation)
            return [str(item) for item in pending if item] if isinstance(pending, list) else []

    def restore_pending_aside(self, chat_id: str, lines: Any, *, limit: int = 80) -> None:
        """取走的旁白没交给模型时放回去，排在这期间新记下的前面。"""
        kept = [str(item)[:4000] for item in (lines if isinstance(lines, (list, tuple)) else []) if item]
        if not kept:
            return
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return
            pending = generation.get("pending_aside")
            if not isinstance(pending, list):
                pending = []
            generation["pending_aside"] = (kept + pending)[-limit:]
            self._db.save(generation)

    def pop_last_turn(self, chat_id, *, role=""):
        with self._db.write() as conn:
            generation = self._read(chat_id)
            if generation is None:
                return
            row = conn.execute("SELECT position,body FROM turns WHERE chat_id=? ORDER BY position DESC LIMIT 1", (chat_id,)).fetchone()
            if row and (not role or json.loads(row[1]).get("role") == role):
                conn.execute("DELETE FROM turns WHERE chat_id=? AND position=?", (chat_id,row[0]))
                generation["updated_at"] = _now_iso()
                self._db.save(generation)

    def note_message_at(self, chat_id: str, at_ms: int) -> None:
        """记下这条对话最后一条消息的时间。只往后推，也不刷新 updated_at。"""
        if not at_ms:
            return
        with self._db.write():
            generation = self._read(chat_id)
            if generation is None:
                return
            try:
                previous = int(generation.get("last_message_at") or 0)
            except (TypeError, ValueError):
                previous = 0
            if at_ms <= previous:
                return
            generation["last_message_at"] = int(at_ms)
            self._db.save(generation)

    def last_message_at(self, chat_id: str) -> int | None:
        with self._lock:
            generation = self._read(chat_id)
            raw = (generation or {}).get("last_message_at")
        try:
            value = int(raw or 0)
        except (TypeError, ValueError):
            return None
        return value or None

    def forget_agent(self, agent_id, *, source=""):
        if not agent_id:
            return
        with self._db.write() as conn:
            sources = [source] if source else [r[0] for r in conn.execute(
                "SELECT chat_id FROM active WHERE json_extract(attrs,'$.agent_id')=?", (agent_id,))]
            conn.executemany("INSERT OR IGNORE INTO forgotten VALUES (?,?)", ((agent_id,s) for s in sources or [""]))

    def is_forgotten(self, agent_id):
        with self._lock:
            return bool(agent_id and self._db.conn.execute(
                "SELECT 1 FROM forgotten WHERE agent_id=? LIMIT 1", (agent_id,)).fetchone())

    def list_group_defaults(self) -> dict[str, str]:
        with self._lock:
            raw = dict(self._groups)
        return {
            key: str(item.get("workspace") or "").strip()
            for key, item in raw.items()
            if key and str(item.get("workspace") or "").strip()
        }

    def get_group_default(self, feishu_chat_id: str) -> str:
        key = (feishu_chat_id or "").strip()
        if not key:
            return ""
        with self._lock:
            item = self._groups.get(key) or {}
        return str(item.get("workspace") or "").strip()

    def set_group_default(self, feishu_chat_id: str, workspace: str) -> None:
        key = (feishu_chat_id or "").strip()
        if not key:
            raise ValueError("没有群号")
        with self._lock:
            entry = self._group_for_update(key)
            entry["workspace"] = workspace
            entry["updated_at"] = _now_iso()
            self._write_group(entry)

    def remember_group_names(self, names: dict[str, str]) -> None:
        """Keep the last nonempty Feishu name, including after the bot leaves the group."""
        with self._lock:
            for key, value in names.items():
                name = value.strip()
                if key.startswith("oc_") and name and self.get_group_name(key) != name:
                    entry = self._group_for_update(key)
                    entry["group_name"] = name
                    self._write_group(entry)

    def get_group_name(self, chat_id: str) -> str:
        with self._lock:
            return (self._groups.get(chat_id) or {}).get("group_name", "")

    def get_chat_peer(self, feishu_chat_id: str) -> str:
        """这条单聊对面的人的 open_id。群和还没记下的单聊返回空串。"""
        key = (feishu_chat_id or "").strip()
        with self._lock:
            item = (self._groups.get(key) or {}) if key else {}
        return str(item.get("peer") or "").strip()

    def set_chat_peer(self, feishu_chat_id: str, open_id: str, *, replace=True) -> bool | None:
        """返回是否有改动。后台补录发现已有另一位单聊对象时返回 None。"""
        key = (feishu_chat_id or "").strip()
        peer = (open_id or "").strip()
        if not key or not peer:
            return
        with self._lock:
            previous = str((self._groups.get(key) or {}).get("peer") or "")
            if previous == peer:
                return False
            if previous and not replace:
                return None
            entry = self._group_for_update(key)
            entry["peer"] = peer
            entry["updated_at"] = _now_iso()
            self._write_group(entry)
            return True

    def get_chat_memory(self, feishu_chat_id: str) -> dict[str, str]:
        """这个群（或单聊）的记忆，以及最后是谁、什么时候改的。没有时 text 是空串。"""
        key = (feishu_chat_id or "").strip()
        with self._lock:
            item = (self._groups.get(key) or {}) if key else {}
        return {
            "text": str(item.get("memory") or "").strip(),
            "by": str(item.get("memory_by") or "").strip(),
            "at": str(item.get("memory_at") or "").strip(),
        }

    def set_chat_memory(self, feishu_chat_id: str, text: str, by: str = "") -> None:
        """整段替换。空串就是清掉。"""
        key = (feishu_chat_id or "").strip()
        if not key:
            raise ValueError("没有会话号")
        body = (text or "").strip()
        with self._lock:
            if not body and not str((self._groups.get(key) or {}).get("memory") or ""):
                return
            entry = self._group_for_update(key)
            entry["memory"] = body
            entry["memory_by"] = (by or "").strip()
            entry["memory_at"] = _now_iso()
            entry["updated_at"] = entry["memory_at"]
            self._write_group(entry)

    def get_chat_agent(self, feishu_chat_id: str, default_backend: str | None = None) -> dict[str, str]:
        """这个群或单聊的后端、模型、思考强度和 Fast。没绑的项用全局默认。"""
        key = (feishu_chat_id or "").strip()
        with self._lock:
            item = (self._groups.get(key) or {}) if key else {}
        current = normalize_backend(item.get("backend") or default_backend)
        def value_for(name: str) -> str:
            owner = item.get(f"{name}_backend")
            if default_backend is not None and owner and owner != current:
                return ""
            return str(item.get(name) or "").strip()

        return {
            "backend": str(item.get("backend") or "").strip(),
            "model": value_for("model"),
            "effort": value_for("effort"),
            "cursor_fast": item.get("cursor_fast", ""),
            "codex_fast": item.get("codex_fast", ""),
        }

    def list_chat_agents(self) -> dict[str, dict[str, str]]:
        with self._lock:
            keys = list(self._groups)
        found = {key: self.get_chat_agent(key) for key in keys}
        return {key: item for key, item in found.items() if any(item.values())}

    def remember_model_backends(self, default_backend: str, *, group_id: str | None = None) -> None:
        """切换后端前补记老数据的模型归属，保留原来的模型和 Fast 偏好。"""
        with self._lock:
            if group_id is None:
                for item in self._groups.values():
                    if not item.get("backend"):
                        owners = {
                            f"{name}_backend": default_backend for name in ("model", "effort")
                            if item.get(name) and not item.get(f"{name}_backend")
                        }
                        if owners:
                            self._write_group(dict(item, **owners))
            for summary in self.list_sessions():
                key = summary["chat_id"]
                active = self._read(key)
                if not active or not active.get("model_override") or active.get("model_backend"):
                    continue
                chat = active.get("feishu_chat_id") or key
                if group_id is not None and group_id != chat:
                    continue
                agent = active.get("agent_id")
                owner = self.get_chat_agent(chat)["backend"] or default_backend
                if agent:
                    owner = backend_of_agent(agent)
                with self._db.write():
                    active["model_backend"] = owner
                    self._db.save(active)

    def set_chat_agent(
        self,
        feishu_chat_id: str,
        *,
        backend: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        default_backend: str = "cursor",
        fast: str | None = None,
        cursor_fast: str | None = None,
        codex_fast: str | None = None,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """一次写入同一群的绑定，返回修改前后的快照。空串表示跟随全局。"""
        key = (feishu_chat_id or "").strip()
        if not key:
            raise ValueError("没有会话号")
        with self._lock:
            before = self.get_chat_agent(key, default_backend)
            previous = normalize_backend(before["backend"] or default_backend)
            selected = before["backend"] if backend is None else backend
            current = normalize_backend(selected or default_backend)
            if fast is not None:
                if current == "codex":
                    codex_fast = fast
                elif current == "cursor":
                    cursor_fast = fast
                elif fast:
                    raise ValueError("Antigravity 不支持 Fast 档位。")
            if current == "antigravity" and effort is not None:
                effort = str(effort).strip().lower()
                if effort and effort not in ANTIGRAVITY_EFFORTS:
                    raise ValueError("Antigravity 思考强度须为 low、medium、high、xhigh、max 或留空。")
            if cursor_fast not in (None, "", "true", "false"):
                raise ValueError("Cursor Fast 只能填 true、false 或空串；Ultrafast 仅支持 Codex。")
            if codex_fast and not normalize_codex_fast(codex_fast):
                raise ValueError("Codex 速度只能设为标准、Fast、Ultrafast 或跟随全局。")
            if current != previous:
                self.remember_model_backends(default_backend, group_id=key)
                if model is None:
                    model = ""
                if effort is None:
                    effort = ""
            entry = self._group_for_update(key)
            if backend is not None:
                entry["backend"] = backend.strip()
            for name, value in (("model", model), ("effort", effort)):
                if value is not None:
                    entry[name] = str(value).strip()
                    entry[f"{name}_backend"] = current if entry[name] else ""
            if cursor_fast is not None:
                entry["cursor_fast"] = cursor_fast
            if codex_fast is not None:
                entry["codex_fast"] = normalize_codex_fast(codex_fast)
            entry["updated_at"] = _now_iso()
            self._write_group(entry)
            return before, self.get_chat_agent(key, default_backend)

    def get_group_reply_mode(self, feishu_chat_id: str) -> str:
        """默认在群里直接回复，明确设置的话题模式单独保留。"""
        key = (feishu_chat_id or "").strip()
        if not key:
            return "group"
        with self._lock:
            item = self._groups.get(key) or {}
        return "topic" if item.get("reply_mode") == "topic" else "group"

    def list_group_reply_modes(self) -> dict[str, str]:
        with self._lock:
            raw = dict(self._groups)
        return {
            key: "topic" if item.get("reply_mode") == "topic" else "group"
            for key, item in raw.items()
            if key
        }

    def set_group_reply_mode(self, feishu_chat_id: str, mode: str) -> None:
        key = (feishu_chat_id or "").strip()
        if not key:
            raise ValueError("没有群号")
        normalized = "group" if (mode or "").strip() == "group" else "topic"
        with self._lock:
            entry = self._group_for_update(key)
            entry["reply_mode"] = normalized
            entry["reply_mode_explicit"] = True
            entry["updated_at"] = _now_iso()
            self._write_group(entry)

    def add_group_topic(
        self,
        feishu_chat_id: str,
        *,
        thread_id: str = "",
        root_id: str = "",
        conv_id: str = "",
        chat_type: str = "",
    ) -> None:
        """直接回复时单独开出的话题。重启后仍接着收。chat_type 记下这是单聊还是群。"""
        key = (feishu_chat_id or "").strip()
        thread_id = (thread_id or "").strip()
        root_id = (root_id or "").strip()
        conv_id = (conv_id or "").strip()
        if not key:
            return
        if not thread_id.startswith("omt_") and not root_id.startswith("om_"):
            return
        with self._lock:
            entry = self._group_for_update(key)
            topics = entry.get("topics")
            if not isinstance(topics, list):
                topics = []
            record = {
                "thread_id": thread_id if thread_id.startswith("omt_") else "",
                "root_id": root_id if root_id.startswith("om_") else "",
                "conv_id": conv_id,
                "chat_type": _topic_chat_type(chat_type),
            }
            kept: list[dict[str, str]] = []
            previous_type = ""
            for item in topics:
                if not isinstance(item, dict):
                    continue
                same_thread = bool(thread_id) and str(item.get("thread_id") or "") == thread_id
                same_root = bool(root_id) and str(item.get("root_id") or "") == root_id
                if same_thread or same_root:
                    previous_type = _topic_chat_type(item.get("chat_type")) or previous_type
                    continue
                kept.append(_topic_record(item))
            if not record["chat_type"]:
                record["chat_type"] = previous_type
            if any(_topic_record(item) == record for item in topics if isinstance(item, dict)):
                return
            kept.append(record)
            entry["topics"] = kept[-40:]
            entry["updated_at"] = _now_iso()
            self._write_group(entry)

    def clear_group_topics(self, feishu_chat_id: str) -> None:
        key = (feishu_chat_id or "").strip()
        if not key:
            return
        with self._lock:
            item = self._groups.get(key)
            if not isinstance(item, dict):
                return
            topics = item.get("topics")
            if not isinstance(topics, list) or not topics:
                return
            item = item.copy()
            item["topics"] = []
            item["updated_at"] = _now_iso()
            self._write_group(item)

    def list_group_topics(self) -> dict[str, list[dict[str, str]]]:
        with self._lock:
            raw = dict(self._groups)
        found: dict[str, list[dict[str, str]]] = {}
        for key, item in raw.items():
            topics = item.get("topics")
            if not isinstance(topics, list):
                continue
            cleaned = [_topic_record(topic) for topic in topics if isinstance(topic, dict)]
            if cleaned:
                found[key] = cleaned
        return found

    def remove(self, chat_id, *, expected_seq=None, cleanup=False):
        with self._lock:
            seq = self.current_seq(chat_id) if expected_seq is None else expected_seq
            if not seq:
                return None
            item = self._db.read(chat_id, seq=seq)
            agent = (item or {}).get("agent_id")
            backend = backend_of_agent(agent) if agent and cleanup else ""
            retired = self._db.close_generation(chat_id, seq, _now_iso(), backend)
            if retired is not None:
                self.archive_revision += 1
            return _public(retired) if retired else None

    def retire_unbound_agent(self, agent, source=""):
        if not agent:
            return
        with self._db.write() as conn:
            if conn.execute("SELECT 1 FROM active WHERE json_extract(attrs,'$.agent_id')=?", (agent,)).fetchone():
                return
            backend = backend_of_agent(agent)
            conn.execute("INSERT OR IGNORE INTO forgotten VALUES (?,?)", (agent, source))
            conn.execute("INSERT OR IGNORE INTO cleanup VALUES (?,?)", (backend, agent))

    def rebind(self, chat_id, old_agent, **changes):
        """Persist the new binding and enqueue cleanup for the superseded backend together."""
        with self.atomic():
            if self.is_stale(chat_id):
                return False
            prior = self._read(chat_id)
            self.upsert(chat_id, clear_agent=True, **changes)
            for agent in {old_agent, (prior or {}).get("agent_id")}:
                self.retire_unbound_agent(agent, chat_id)
            return True

    def bound_agent(self, chat_id):
        with self._lock:
            item = self._read(chat_id)
            return (item or {}).get("agent_id") or ""

    def cleanup_pending(self, backend, agent):
        with self._lock:
            return self._db.conn.execute("""SELECT 1 FROM cleanup WHERE backend=? AND agent_id=?
                AND NOT EXISTS (SELECT 1 FROM active WHERE json_extract(attrs,'$.agent_id')=?)""",
                (backend, agent, agent)).fetchone() is not None

    def cleanup_jobs(self):
        with self._lock:
            return self._db.conn.execute("""SELECT backend,agent_id FROM cleanup WHERE NOT EXISTS
                (SELECT 1 FROM active WHERE json_extract(attrs,'$.agent_id')=cleanup.agent_id)""").fetchall()

    def cleanup_done(self, backend, agent_id):
        with self._db.write() as conn:
            conn.execute("DELETE FROM cleanup WHERE backend=? AND agent_id=?", (backend,agent_id))

    def clear(self):
        return [old for item in self.list_sessions()
                if (old := self.remove(item["chat_id"], expected_seq=item["seq"])) is not None]

    def _group_for_update(self, key: str) -> dict[str, Any]:
        item = self._groups.get(key)
        return item.copy() if item is not None else _normalize_group({"chat_id": key})

    def _write_group(self, item: dict[str, Any]) -> None:
        key = str(item.get("chat_id") or "")
        path = self._groups_dir / f"{_file_stem(key)}.json"
        write_text_atomic(path, json.dumps(item, ensure_ascii=False, indent=2), require_replace=True)
        self._groups[key] = item


def _read_doc(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"会话文件损坏: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"会话文件必须是对象: {path}")
    return data


def _topic_chat_type(value: object) -> str:
    text = str(value or "").strip()
    if text in {"p2p", "group"}:
        return text
    return ""


def _topic_record(item: dict[str, Any]) -> dict[str, str]:
    return {
        "thread_id": str(item.get("thread_id") or ""),
        "root_id": str(item.get("root_id") or ""),
        "conv_id": str(item.get("conv_id") or ""),
        "chat_type": _topic_chat_type(item.get("chat_type")),
    }


def _normalize_group(item: dict[str, Any]) -> dict[str, Any]:
    topics = item.get("topics")
    cleaned: list[dict[str, str]] = []
    if isinstance(topics, list):
        for topic in topics:
            if not isinstance(topic, dict):
                continue
            cleaned.append(_topic_record(topic))
    return {
        "chat_id": str(item.get("chat_id") or ""),
        "group_name": str(item.get("group_name") or "").strip(),
        "workspace": str(item.get("workspace") or "").strip(),
        # 旧版自动写入 topic。切换默认值后，只有后来明确设置的话题模式才继续覆盖默认值。
        "reply_mode": "topic" if item.get("reply_mode_explicit") is True and item.get("reply_mode") == "topic" else "group",
        "reply_mode_explicit": item.get("reply_mode_explicit") is True,
        # 这个群或单聊绑定的后端、模型、思考强度。空着就用 config.json 的全局默认。
        "backend": str(item.get("backend") or "").strip(),
        "model": str(item.get("model") or "").strip(),
        "model_backend": str(item.get("model_backend") or ""),
        "effort_backend": str(item.get("effort_backend", item.get("model_backend")) or ""),
        "effort": str(item.get("effort") or "").strip(),
        "cursor_fast": normalize_fast(item.get("cursor_fast")),
        "codex_fast": normalize_codex_fast(item.get("codex_fast")),
        # 单聊才有：这条单聊对面是谁。飞书给每个人和机器人的单聊各一个会话号，这里记下对应的 open_id。
        "peer": str(item.get("peer") or "").strip(),
        # 这个群（或单聊）的记忆：新对话的第一轮带给模型。退群时清掉。
        "memory": str(item.get("memory") or "").strip(),
        "memory_by": str(item.get("memory_by") or "").strip(),
        "memory_at": str(item.get("memory_at") or "").strip(),
        "topics": cleaned,
        "updated_at": str(item.get("updated_at") or ""),
    }


def _message_id_list(message_ids: Any) -> list[str]:
    found: list[str] = []
    for item in message_ids or []:
        text = str(item or "").strip()
        if text and text not in found:
            found.append(text)
    return found


def _delivered_list(generation: dict[str, Any]) -> list[str]:
    raw = generation.get("delivered_message_ids")
    if not isinstance(raw, list):
        return []
    return _message_id_list(raw)


def _pending_list(generation: dict[str, Any]) -> list[str]:
    return _id_field(generation, "pending_message_ids")


def _id_field(generation: dict[str, Any], name: str) -> list[str]:
    raw = generation.get(name)
    if not isinstance(raw, list):
        return []
    return _message_id_list(raw)


def _link_map(generation: dict[str, Any]) -> dict[str, list[str]]:
    raw = generation.get("message_links")
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, list[str]] = {}
    for key, value in raw.items():
        mid = str(key or "").strip()
        if not mid:
            continue
        cleaned[mid] = _message_id_list(value if isinstance(value, list) else [])
    return cleaned


def _blank_generation(chat_id: str, seq: int, now: str) -> dict[str, Any]:
    return {
        "seq": seq,
        "lifecycle": "active",
        "closed_at": "",
        "chat_id": chat_id,
        "chat_type": "",
        "agent_id": None,
        "workspace": "",
        "status": "idle",
        "last_prompt": "",
        "last_result": "",
        "mode": "agent",
        "model_override": "",
        "thread_id": "",
        "feishu_chat_id": "",
        "turns": [],
        "created_at": now,
        "updated_at": now,
    }


def _public(generation: dict[str, Any]) -> dict[str, Any]:
    return {key: deepcopy(value) for key, value in generation.items() if key not in _PUBLIC_SKIP}
