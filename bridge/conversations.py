"""Transactional storage for active conversations and on-demand local archives."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

FORMAT = 1
LEDGERS = ("delivered_message_ids", "pending_message_ids", "inflight_message_ids", "outbound_message_ids")
SUMMARY = (
    "chat_type",
    "feishu_chat_id",
    "thread_id",
    "agent_id",
    "backend",
    "external_label",
    "workspace",
    "status",
    "mode",
    "model_override",
    "model_backend",
    "has_prior_agent_turns",
    "last_message_at",
    "created_at",
    "updated_at",
)
LIVE_SCHEMA = """
CREATE TABLE registry(chat_id TEXT PRIMARY KEY, max_seq INTEGER NOT NULL, peer TEXT);
CREATE INDEX peers ON registry(peer) WHERE peer IS NOT NULL;
CREATE TABLE active(chat_id TEXT PRIMARY KEY REFERENCES registry, seq INTEGER NOT NULL CHECK(seq>0),
                    attrs TEXT NOT NULL, UNIQUE(chat_id,seq));
CREATE TABLE turns(chat_id TEXT NOT NULL, seq INTEGER NOT NULL, position INTEGER NOT NULL,
                   body TEXT NOT NULL, PRIMARY KEY(chat_id,seq,position),
                   FOREIGN KEY(chat_id,seq) REFERENCES active(chat_id,seq) ON DELETE CASCADE);
CREATE TABLE ledger(chat_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
                    position INTEGER NOT NULL, message_id TEXT NOT NULL,
                    PRIMARY KEY(chat_id,seq,kind,position), UNIQUE(chat_id,seq,kind,message_id),
                    FOREIGN KEY(chat_id,seq) REFERENCES active(chat_id,seq) ON DELETE CASCADE);
CREATE TABLE forgotten(agent_id TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(agent_id,source));
CREATE TABLE cleanup(backend TEXT NOT NULL, agent_id TEXT NOT NULL, PRIMARY KEY(backend,agent_id));
"""
HISTORY_SCHEMA = """
CREATE TABLE archive(chat_id TEXT NOT NULL, seq INTEGER NOT NULL, closed_at TEXT NOT NULL,
                     chat_type TEXT NOT NULL, detail TEXT NOT NULL, last_chat_ms INTEGER,
                     feishu_chat_id TEXT AS (json_extract(detail,'$.feishu_chat_id')) VIRTUAL,
                     external_label TEXT AS (json_extract(detail,'$.external_label')) VIRTUAL,
                     PRIMARY KEY(chat_id,seq));
"""
ARCHIVE_PAGE_INDEX = (
    "CREATE INDEX archive_page ON archive(last_chat_ms DESC,chat_id DESC,seq DESC,closed_at,chat_type,feishu_chat_id,external_label)"
)
ARCHIVE_PAGE_COLUMNS = ("chat_id", "seq", "closed_at", "chat_type", "feishu_chat_id", "last_chat_ms", "external_label")

# Keep the list query on small timestamps even when individual messages are large.
CHAT_ROLE_FILTER = "json_extract(body,'$.role') IN ('user','assistant')"
TURN_TIME_INDEX = ("CREATE INDEX IF NOT EXISTS turn_chat_times ON turns"
                   "(chat_id,seq,json_extract(body,'$.at')) WHERE " + CHAT_ROLE_FILTER)


@dataclass(frozen=True)
class HistoryPage:
    number: int
    pages: int
    total: int
    rows: list[dict]


def chat_time_ms(at):
    if isinstance(at, str) and at:
        try:
            return round(datetime.fromisoformat(at).timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            pass
    return None


def last_chat_ms(item):
    """Only dated local messages count. Topic polling and retirement can also update bookkeeping clocks."""
    times = (chat_time_ms(turn.get("at")) for turn in item.get("turns") or ()
             if isinstance(turn, dict) and turn.get("role") in ("user", "assistant"))
    return max((stamp for stamp in times if stamp is not None), default=None)


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def connect(path: Path, mode: str):
    return sqlite3.connect(
        path.resolve().as_uri() + "?mode=" + mode,
        uri=True,
        autocommit=True,
        check_same_thread=False,
        timeout=3,
    )


def set_durability(conn, schema):
    if schema not in {"main", "history"}:
        raise ValueError(schema)
    if conn.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0] != "delete":
        raise RuntimeError(f"{schema} 需要 SQLite DELETE 回滚日志")
    conn.execute(f"PRAGMA {schema}.synchronous=FULL")
    if conn.execute(f"PRAGMA {schema}.synchronous").fetchone()[0] != 2:
        raise RuntimeError(f"{schema} 无法启用同步写入")


def initialize(directory: Path, source_hash: str = "") -> None:
    """Create a database pair in a new directory. Publication is the caller's atomic rename."""
    directory.mkdir()
    (directory / "history").mkdir()
    identity = uuid.uuid4().hex
    for path, ddl, role in [
        (directory / "live.sqlite3", LIVE_SCHEMA, "live"),
        (directory / "history/archive.sqlite3", HISTORY_SCHEMA + ARCHIVE_PAGE_INDEX, "archive"),
    ]:
        with closing(connect(path, "rwc")) as conn:
            conn.executescript(ddl)
            conn.execute(
                "CREATE TABLE identity(role TEXT PRIMARY KEY, version INTEGER, dataset TEXT, source TEXT)"
            )
            conn.execute("INSERT INTO identity VALUES (?,?,?,?)", (role, FORMAT, identity, source_hash))


def identity(conn, schema, role):
    if schema not in {"main", "history"}:
        raise ValueError(schema)
    rows = conn.execute(f"SELECT role,version,dataset,source FROM {schema}.identity").fetchall()
    if len(rows) != 1 or rows[0][:2] != (role, FORMAT):
        raise RuntimeError("会话数据库类型或版本不匹配")
    return rows[0][2:]


def peer_for(item):
    if item.get("chat_type") == "p2p":
        value = item.get("feishu_chat_id") or item.get("chat_id") or ""
        if value.startswith("oc_"):
            return value
    return None


def archive_row(conn, item):
    detail = dict(item)
    keys = [detail.pop(name) for name in ("chat_id", "seq", "closed_at", "chat_type")]
    detail.pop("lifecycle")
    conn.execute(
        "INSERT INTO history.archive(chat_id,seq,closed_at,chat_type,detail,last_chat_ms) VALUES (?,?,?,?,?,?)",
        (*keys, encode(detail), last_chat_ms(item)),
    )


def archive_record(row):
    chat, seq, closed, kind, detail = row
    return dict(
        json.loads(detail), chat_id=chat, seq=seq, closed_at=closed, chat_type=kind, lifecycle="retired"
    )


class Conversations:
    def __init__(self, directory: Path):
        self.path = directory / "live.sqlite3"
        self.archive = directory / "history/archive.sqlite3"
        self.lock = threading.RLock()
        self.conn = connect(self.path, "rw")
        try:
            self.identity = identity(self.conn, "main", "live")
            with closing(connect(self.archive, "rw")) as archive:
                if identity(archive, "main", "archive") != self.identity:
                    raise RuntimeError("历史库与活动库不属于同一数据集")
                self._ensure_archive_page_index(archive)
            set_durability(self.conn, "main")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute(TURN_TIME_INDEX)
            self.conn.create_function("chat_time_ms", 1, chat_time_ms)
        except BaseException:
            self.conn.close()
            raise

    @staticmethod
    def _ensure_archive_page_index(conn):
        """Backfill the list metadata once, in the same transaction as its index."""
        def columns():
            return {row[1] for row in conn.execute("PRAGMA table_xinfo(archive)")}

        def has_page_index():
            return bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='archive_page'"
                ).fetchone()
            )

        required = {"feishu_chat_id", "last_chat_ms", "external_label"}
        if required <= columns() and has_page_index():
            return
        set_durability(conn, "main")
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = columns()
            if "feishu_chat_id" not in existing:
                conn.execute("ALTER TABLE archive ADD COLUMN feishu_chat_id TEXT "
                             "AS (json_extract(detail,'$.feishu_chat_id')) VIRTUAL")
            if "last_chat_ms" not in existing:
                conn.execute("ALTER TABLE archive ADD COLUMN last_chat_ms INTEGER")
                conn.create_function("last_local_chat_ms", 1, lambda body: last_chat_ms(json.loads(body)))
                conn.execute("UPDATE archive SET last_chat_ms=last_local_chat_ms(detail)")
            if "external_label" not in existing:
                conn.execute("ALTER TABLE archive ADD COLUMN external_label TEXT "
                             "AS (json_extract(detail,'$.external_label')) VIRTUAL")
            if not required <= existing or not has_page_index():
                conn.execute("DROP INDEX IF EXISTS archive_page")
                conn.execute(ARCHIVE_PAGE_INDEX)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @contextmanager
    def reader(self):
        with closing(connect(self.archive, "ro")) as conn:
            if identity(conn, "main", "archive") != self.identity:
                raise RuntimeError("历史库与活动库不属于同一数据集")
            yield conn

    @contextmanager
    def write(self):
        with self.lock:
            if self.conn.in_transaction:
                # Only nested operations on this thread can enter under the RLock.
                yield self.conn
                return
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise

    @contextmanager
    def attached(self):
        with self.lock:
            uri = self.archive.resolve().as_uri() + "?mode=rw"
            set_durability(self.conn, "main")
            self.conn.execute("ATTACH DATABASE ? AS history", (uri,))
            try:
                if identity(self.conn, "history", "archive") != self.identity:
                    raise RuntimeError("历史库标识不匹配")
                set_durability(self.conn, "history")
                yield
            finally:
                self.conn.execute("DETACH DATABASE history")

    def create(self, item):
        chat, seq = item["chat_id"], item["seq"]
        self.conn.execute(
            """INSERT INTO registry VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                          max_seq=max(max_seq,excluded.max_seq),peer=coalesce(excluded.peer,peer)""",
            (chat, seq, peer_for(item)),
        )
        self.conn.execute("INSERT INTO active VALUES (?,?,'{}')", (chat, seq))
        self.save(item)
        if item.get("turns"):
            self.conn.executemany(
                "INSERT INTO turns VALUES (?,?,?,?)",
                ((chat, seq, i, encode(t)) for i, t in enumerate(item["turns"])),
            )

    def read(self, chat, ledgers=(), *, turns=False, seq=None):
        row = self.conn.execute("SELECT seq,attrs FROM active WHERE chat_id=?", (chat,)).fetchone()
        if row is None or (seq is not None and row[0] != seq):
            return None
        n, attrs = row
        item = dict(json.loads(attrs), chat_id=chat, seq=n)
        if turns and "turns" in item:
            rows = self.conn.execute(
                "SELECT body FROM turns WHERE chat_id=? AND seq=? ORDER BY position", (chat, n)
            )
            item["turns"] = [json.loads(r[0]) for r in rows]
        else:
            item.pop("turns", None)
        for name in LEDGERS:
            if name not in ledgers:
                item.pop(name, None)
            elif name in item:
                rows = self.conn.execute(
                    """SELECT message_id FROM ledger WHERE chat_id=? AND seq=?
                                         AND kind=? ORDER BY position""",
                    (chat, n, name),
                )
                item[name] = [r[0] for r in rows]
        return item

    def save(self, item):
        """Persist the supplied metadata and ledgers. Unloaded ledger/turn markers stay intact."""
        chat, seq = item["chat_id"], item["seq"]
        old = self.conn.execute("SELECT attrs FROM active WHERE chat_id=? AND seq=?", (chat, seq)).fetchone()
        if old is None:
            raise RuntimeError("活动代已变化")
        before = json.loads(old[0])
        attrs = {k: v for k, v in item.items() if k not in ("chat_id", "seq", "turns", *LEDGERS)}
        for key in (*LEDGERS, "turns"):
            if key in item or key in before:
                attrs[key] = []
        if attrs != before:
            self.conn.execute(
                "UPDATE active SET attrs=? WHERE chat_id=? AND seq=?", (encode(attrs), chat, seq)
            )
        peer = peer_for(item)
        if peer:
            self.conn.execute(
                "UPDATE registry SET peer=? WHERE chat_id=? AND peer IS NOT ?", (peer, chat, peer)
            )
        for name in LEDGERS:
            if name in item:
                self._save_ledger(chat, seq, name, item[name])

    def _save_ledger(self, chat, seq, kind, values):
        key = (chat, seq, kind)
        rows = self.conn.execute(
            """SELECT message_id FROM ledger WHERE chat_id=? AND seq=? AND kind=?
                                 ORDER BY position""",
            key,
        )
        previous = [r[0] for r in rows]
        values = list(dict.fromkeys(values))
        common = 0
        while common < min(len(previous), len(values)) and previous[common] == values[common]:
            common += 1
        if common < len(previous):
            self.conn.execute(
                "DELETE FROM ledger WHERE chat_id=? AND seq=? AND kind=? AND position>=?", (*key, common)
            )
        self.conn.executemany(
            "INSERT INTO ledger VALUES (?,?,?,?,?)",
            ((*key, pos, value) for pos, value in enumerate(values[common:], common)),
        )

    def summaries(self, *, latest_chat_first=False, newest_opened_first=False):
        columns = ",".join("json_extract(attrs,'$." + k + "')" for k in SUMMARY)
        fields = ("chat_id", "seq", *SUMMARY, "last_prompt")
        order = "json_extract(attrs,'$.updated_at') DESC,chat_id"
        projection = f"chat_id,seq,{columns},substr(json_extract(attrs,'$.last_prompt'),1,80)"
        if latest_chat_first:
            projection += f""", (SELECT max(chat_time_ms(json_extract(body,'$.at')))
                                  FROM turns INDEXED BY turn_chat_times
                                  WHERE chat_id=active.chat_id AND seq=active.seq AND {CHAT_ROLE_FILTER}) AS last_chat_ms"""
            fields += ("last_chat_ms",)
            order = "last_chat_ms DESC,chat_id DESC"
        elif newest_opened_first:
            order = "julianday(json_extract(attrs,'$.created_at')) DESC,rowid DESC"
        rows = self.conn.execute(
            f"SELECT {projection} FROM active ORDER BY {order}"
        )
        return [dict(zip(fields, row)) for row in rows]

    def close_generation(self, chat, seq, timestamp, backend=""):
        with self.attached(), self.write() as conn:
            item = self.read(chat, LEDGERS, turns=True, seq=seq)
            if item is None:
                if not conn.execute(
                    "SELECT 1 FROM history.archive WHERE chat_id=? AND seq=?", (chat, seq)
                ).fetchone():
                    raise ValueError("关闭请求的会话代号不匹配")
                return None
            item.update(closed_at=timestamp, updated_at=timestamp, lifecycle="retired")
            archive_row(conn, item)
            agent = item.get("agent_id")
            if agent:
                conn.execute("INSERT OR IGNORE INTO forgotten VALUES (?,?)", (agent, chat))
                if backend:
                    conn.execute("INSERT OR IGNORE INTO cleanup VALUES (?,?)", (backend, agent))
            conn.execute("DELETE FROM active WHERE chat_id=? AND seq=?", (chat, seq))
            return item

    def history_page(self, number=1, *, size=50):
        if size < 1:
            raise ValueError("每页条数必须大于零")
        query = ("SELECT " + ",".join(ARCHIVE_PAGE_COLUMNS) + " FROM archive ORDER BY "
                 "last_chat_ms DESC,chat_id DESC,seq DESC LIMIT ? OFFSET ?")
        with self.reader() as conn:
            conn.execute("BEGIN")
            total = conn.execute("SELECT count(*) FROM archive").fetchone()[0]
            pages = (total + size - 1) // size
            number = min(max(1, number), pages) if pages else 0
            rows = conn.execute(query, (size, max(0, number - 1) * size)).fetchall()
        return HistoryPage(number, pages, total, [dict(zip(ARCHIVE_PAGE_COLUMNS, row)) for row in rows])

    def history_detail(self, chat, seq):
        with self.reader() as conn:
            row = conn.execute(
                "SELECT chat_id,seq,closed_at,chat_type,detail FROM archive WHERE chat_id=? AND seq=?",
                (chat, seq),
            ).fetchone()
        return archive_record(row) if row else None
