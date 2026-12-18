import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from bridge import conversations
from bridge.store import SessionStore
from tools.migrate_sessions import migrate


def test_generation_fence_rejects_delayed_result_and_stale_bulk_close(tmp_path):
    store = SessionStore(tmp_path)
    first = store.upsert("a", agent_id="old")["seq"]
    with store.generation("a", first):
        store.remove("a", expected_seq=first, cleanup=True)
        with ThreadPoolExecutor() as pool:
            assert pool.submit(store.upsert, "a", agent_id="new").result()["seq"] == 2
        assert store.upsert("a", status="error") == {}
        store.append_turn("a", "assistant", "delayed")
        assert store.remove("a", expected_seq=first) is None
        assert store.settle_delivery("a", ["late"], [], True) == ["late"]
    assert store.get("a")["agent_id"] == "new"
    assert store.get("a")["turns"] == []
    assert store.delivered_message_ids("a") == set()
    assert store.cleanup_jobs() == [("cursor", "old")]
    store.cleanup_done("cursor", "old")
    assert store.is_forgotten("old")
    store.close()


def test_absent_scope_cannot_allocate_after_intervening_generation(tmp_path):
    store = SessionStore(tmp_path)
    with store.turn_scope("a"), ThreadPoolExecutor() as pool:
        pool.submit(store.upsert, "a").result()
        pool.submit(store.remove, "a").result()
        assert store.is_stale("a")
        assert store.upsert("a", last_result="late") == {}
    assert store.current_seq("a") == 0
    store.close()


def test_busy_commit_rolls_back_both_databases_and_can_be_retried(tmp_path):
    store = SessionStore(tmp_path)
    store.upsert("a", agent_id="x")
    archive = tmp_path / "conversations/history/archive.sqlite3"
    store._db.conn.execute("PRAGMA busy_timeout=40")
    with closing(conversations.connect(archive, "ro")) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT seq FROM archive").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            store.remove("a", expected_seq=1, cleanup=True)
        assert store.current_seq("a") == 1
        assert not store.cleanup_jobs() and not store.is_forgotten("x")
    assert store.history_detail("a", 1) is None
    assert store.remove("a", expected_seq=1, cleanup=True)
    store.close()


@pytest.mark.parametrize("point", ["archive_insert", "active_delete", "committed"])
def test_abrupt_process_exit_leaves_exactly_one_owner(tmp_path, point):
    store = SessionStore(tmp_path)
    store.upsert("a", agent_id="x")
    store.append_turn("a", "user", "preserved")
    store.close()
    script = """
import os, sys
from pathlib import Path
from bridge.store import SessionStore
store = SessionStore(Path(sys.argv[1]))
point = sys.argv[2]
if point != 'committed':
    def crash():
        os._exit(45)
    store._db.conn.create_function('crash', 0, crash)
    if point == 'active_delete':
        store._db.conn.execute('CREATE TEMP TRIGGER stop AFTER DELETE ON active BEGIN SELECT crash(); END')
    else:
        import bridge.conversations as sql
        original = sql.archive_row
        def insert(conn, item):
            original(conn,item)
            os._exit(45)
        sql.archive_row = insert
store.remove("a", expected_seq=1, cleanup=True)
os._exit(45)
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path), point],
        cwd=Path(__file__).resolve().parents[1],
        timeout=20,
    )
    assert proc.returncode == 45
    store = SessionStore(tmp_path)
    active, closed = store.get("a"), store.history_detail("a", 1)
    assert bool(active) != bool(closed)
    assert bool(closed) == (point == "committed") == bool(store.cleanup_jobs())
    assert (active or closed)["turns"][0]["text"] == "preserved"
    store.close()


def test_settlement_undoes_outbound_consumption_when_receipt_fails(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    store.upsert("a")
    store.enqueue_pending_messages("a", ["one", "two", "tail"])
    assert store.take_pending_messages("a", 2) == ["one", "two"]
    store.stage_outbound_message("a", "card")
    old = store.get("a")
    with monkeypatch.context() as patch:

        def fail(*_):
            raise OSError("receipt write failed")

        patch.setattr(store, "commit_delivered_messages", fail)
        with pytest.raises(OSError):
            store.settle_delivery("a", ["one", "two"], ["aside"], False)
    assert store.get("a") == old
    assert store.settle_delivery("a", ["one", "two"], ["aside"], False) == ["card"]
    fresh = store.get("a")
    assert fresh["pending_message_ids"] == ["one", "two", "tail"]
    assert fresh["pending_aside"] == ["aside"]
    assert fresh["delivered_message_ids"] == ["card"]
    store.close()


def test_history_page_uses_covering_index_and_no_live_path_reads_history(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    for n in range(3):
        store.upsert("a")
        store.append_turn("a", "user", str(n))
        store.remove("a")
    sql = []
    connect = conversations.connect

    def traced(*args):
        conn = connect(*args)
        conn.set_trace_callback(sql.append)
        return conn

    monkeypatch.setattr(conversations, "connect", traced)
    store.upsert("a")
    store.append_turn("a", "user", "active")
    store.commit_delivered_messages("a", ["receipt"])
    store.list_sessions()
    store.list_p2p_chat_ids()
    assert sql == []
    row = store.history_page(size=1).rows[0]
    assert row["seq"] == 3 and "detail" not in row
    assert not any("detail" in query.lower() for query in sql)
    assert [store.history_page(n, size=1).rows[0]["seq"] for n in (2, 3)] == [2, 1]
    assert store.history_detail("a", 2)["turns"][0]["text"] == "1"
    with store._db.reader() as conn:
        query = next(query for query in sql if " FROM archive ORDER BY " in query)
        assert "archive_page" in str(conn.execute("EXPLAIN QUERY PLAN " + query).fetchall())
        # SQLite can omit "COVERING" from its plan for a virtual column. Inspect actual read opcodes.
        index_root = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='archive_page'").fetchone()[0]
        ops = conn.execute("EXPLAIN " + query).fetchall()
        indexes = {p1 for _, op, p1, p2, *_ in ops if op == "OpenRead" and p2 == index_root}
        assert indexes and all(row[2] in indexes for row in ops if row[1] == "Column")
        assert not any(row[1] in ("Function", "PureFunc") for row in ops)
    store.close()


def test_old_archive_gets_indexed_parent_without_changing_the_snapshot(tmp_path):
    store = SessionStore(tmp_path)
    store.close()
    archive = tmp_path / "conversations/history/archive.sqlite3"
    body = json.dumps({"feishu_chat_id": "oc_group", "turns": [
        {"role": "assistant", "text": "preserved", "at": "2026-01-01T00:00:00Z"}]})
    with closing(conversations.connect(archive, "rw")) as conn:
        conn.executescript("""
            DROP TABLE archive;
            CREATE TABLE archive(chat_id TEXT, seq INTEGER, closed_at TEXT, chat_type TEXT, detail TEXT,
                                 PRIMARY KEY(chat_id,seq));
            CREATE INDEX archive_page ON archive(closed_at DESC,chat_id DESC,seq DESC,chat_type);
        """)
        conn.execute("INSERT INTO archive VALUES ('om_topic',1,'2026-01-01','group',?)", (body,))
    for _ in range(2):
        store = SessionStore(tmp_path)
        row = store.history_page().rows[0]
        assert row["feishu_chat_id"] == "oc_group" and row["last_chat_ms"] == 1767225600000
        assert row["external_label"] is None
        with store._db.reader() as conn:
            assert conn.execute("SELECT detail FROM archive").fetchone() == (body,)
        store.close()


def test_previous_archive_gets_external_label_virtual_column_with_covering_index(tmp_path):
    store = SessionStore(tmp_path)
    store.close()
    archive = tmp_path / "conversations/history/archive.sqlite3"
    body = json.dumps({"external_label": "线上日志排查", "turns": [
        {"role": "user", "text": "查", "at": "2026-01-02T00:00:00Z"}]})
    with closing(conversations.connect(archive, "rw")) as conn:
        conn.executescript("""
            DROP TABLE archive;
            CREATE TABLE archive(chat_id TEXT NOT NULL, seq INTEGER NOT NULL, closed_at TEXT NOT NULL,
                                 chat_type TEXT NOT NULL, detail TEXT NOT NULL, last_chat_ms INTEGER,
                                 feishu_chat_id TEXT AS (json_extract(detail,'$.feishu_chat_id')) VIRTUAL,
                                 PRIMARY KEY(chat_id,seq));
            CREATE INDEX archive_page ON archive(last_chat_ms DESC,chat_id DESC,seq DESC,closed_at,chat_type,feishu_chat_id);
        """)
        conn.execute(
            "INSERT INTO archive(chat_id,seq,closed_at,chat_type,detail,last_chat_ms) VALUES ('ext_1',1,'2026-01-02','external',?,1767312000000)",
            (body,),
        )
    store = SessionStore(tmp_path)
    try:
        row = store.history_page().rows[0]
        assert row["external_label"] == "线上日志排查"
        with store._db.reader() as conn:
            assert conn.execute("SELECT detail FROM archive").fetchone() == (body,)
            query = (
                "SELECT " + ",".join(conversations.ARCHIVE_PAGE_COLUMNS)
                + " FROM archive ORDER BY last_chat_ms DESC,chat_id DESC,seq DESC LIMIT 50 OFFSET 0"
            )
            assert "archive_page" in str(conn.execute("EXPLAIN QUERY PLAN " + query).fetchall())
            index_root = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='archive_page'").fetchone()[0]
            ops = conn.execute("EXPLAIN " + query).fetchall()
            indexes = {p1 for _, op, p1, p2, *_ in ops if op == "OpenRead" and p2 == index_root}
            assert indexes and all(r[2] in indexes for r in ops if r[1] == "Column")
            assert not any(r[1] in ("Function", "PureFunc") for r in ops)
    finally:
        store.close()
    # 缺失 archive_page 索引时可自动补建且不因 DROP INDEX 报错。
    with closing(conversations.connect(archive, "rw")) as conn:
        conn.execute("DROP INDEX archive_page")
    store = SessionStore(tmp_path)
    try:
        with store._db.reader() as conn:
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='archive_page'").fetchone()
    finally:
        store.close()


def test_mismatch_missing_store_and_incomplete_migration_fail_closed(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        store = SessionStore(root)
        store.close()
    history = Path("conversations/history/archive.sqlite3")
    (b / history).replace(a / history)
    with pytest.raises(RuntimeError, match="数据集"):
        SessionStore(a)
    with pytest.raises(sqlite3.OperationalError):
        SessionStore(b)
    assert not (b / history).exists()
    (a / ".session-migration").touch()
    with pytest.raises(RuntimeError, match="迁移"):
        SessionStore(a)


def test_migration_requires_unique_generations_before_publishing(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "a.json"
    gen = dict(seq=1, lifecycle="active", turns=[dict(role="user", text="")])
    path.write_text(json.dumps(dict(chat_id="a", generations=[gen, gen])), encoding="utf8")
    with pytest.raises(ValueError):
        migrate(tmp_path, "apply")
    assert not (tmp_path / "conversations").exists()
    path.write_text(json.dumps(dict(chat_id="a", generations=[gen])), encoding="utf8")
    result = migrate(tmp_path, "apply")
    try:
        assert result["active"] == 1 and result["messages"] == 1
        assert migrate(tmp_path, "verify") == migrate(tmp_path, "apply")
    finally:
        (Path(result["backup"]) / "a.json").chmod(0o600)


def test_disk_full_while_archiving_preserves_active_and_retry_succeeds(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    store.upsert("a", agent_id="x")
    store.append_turn("a", "user", "x" * 60000)
    archive_row = conversations.archive_row

    def no_space(conn, item):
        pages = conn.execute("PRAGMA history.page_count").fetchone()[0]
        conn.execute(f"PRAGMA history.max_page_count={pages}")
        archive_row(conn, item)

    with monkeypatch.context() as patch:
        patch.setattr(conversations, "archive_row", no_space)
        with pytest.raises(sqlite3.OperationalError, match="full"):
            store.remove("a", expected_seq=1, cleanup=True)
    assert store.current_seq("a") == 1
    assert store.history_detail("a", 1) is None
    assert not store.is_forgotten("x") and not store.cleanup_jobs()
    assert store.remove("a", expected_seq=1, cleanup=True)["agent_id"] == "x"
    store.close()


def test_active_and_closed_lists_follow_dated_local_messages(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    now = "2026-01-01T00:00:01Z"

    def clock(*, timespec="seconds"):
        return datetime.fromisoformat(now).isoformat(timespec=timespec)

    monkeypatch.setattr("bridge.store._now_iso", clock)
    empty = store.history_page()
    assert (empty.number, empty.pages, empty.total, empty.rows) == (0, 0, 0, [])
    store.upsert("old")
    now = "2025-12-31T19:00:02-05:00"
    store.upsert("new")
    store.upsert("same_second")
    now = "2025-12-31T19:00:02.120-05:00"
    store.append_turn("old", "user", "earlier within the same second")
    now = "2025-12-31T19:00:02.850-05:00"
    store.append_turn("new", "user", "latest user message")
    assert [r["chat_id"] for r in store.list_sessions()] == ["new", "old", "same_second"]
    assert [r["chat_id"] for r in store.list_sessions(latest_chat_first=True)] == ["new", "old", "same_second"]
    now = "2026-02-01T18:00:00.582+08:00"
    store.append_turn("old", "assistant", "newest reply in the oldest conversation")
    assert store.get("old")["updated_at"] == clock()
    store.upsert("old", status="idle")
    assert [r["chat_id"] for r in store.list_sessions()] == ["old", "new", "same_second"]
    now = "2026-02-01T10:00:00.107Z"
    store.append_turn("new", "user", "earlier message")
    now = "2026-03-01T00:00:00Z"
    store.note_message_at("new", 1999999999999)
    store.upsert("same_second", status="idle")
    rows = store.list_sessions(latest_chat_first=True)
    assert [r["chat_id"] for r in rows] == ["old", "new", "same_second"]
    assert [r["last_chat_ms"] for r in rows] == [1769940000582, 1769940000107, None]
    assert [r["chat_id"] for r in store.list_sessions(newest_opened_first=True)] == ["same_second", "new", "old"]
    store.remove("old")
    store.remove("new")
    store.remove("same_second")
    assert store.archive_revision == 3
    page = store.history_page(1, size=2)
    assert (page.number, page.pages, page.total) == (1, 2, 3)
    assert [r["chat_id"] for r in page.rows] == ["old", "new"]
    assert [r["last_chat_ms"] % 1000 for r in page.rows] == [582, 107]
    last = store.history_page(900, size=2)
    assert last.number == 2 and [r["last_chat_ms"] for r in last.rows] == [None]
    store.upsert("old")
    assert store.list_sessions(latest_chat_first=True)[0]["last_chat_ms"] is None
    store.close()


def test_active_view_indexes_existing_turns_and_tracks_removal(tmp_path):
    store = SessionStore(tmp_path)
    store.upsert("older")
    store.upsert("newer")
    store.upsert("empty")
    # Simulate a live database from before the timestamp index existed.
    with store._db.write() as conn:
        conn.execute("DROP INDEX turn_chat_times")
        messages = [
            ("older", "user", "2026-01-02T01:00:00+01:00"),
            ("older", "assistant", "invalid"),
            ("older", "system", "2030-01-01T00:00:00Z"),
            ("newer", "user", "2026-01-02T00:00:00Z"),
            ("newer", "assistant", "2026-01-03T00:00:00Z"),
            ("empty", "user", None),
        ]
        for pos, (chat, role, at) in enumerate(messages):
            conn.execute("INSERT INTO turns VALUES (?,1,?,?)", (chat, pos, json.dumps(dict(role=role, at=at))))
    store.close()
    store = SessionStore(tmp_path)
    try:
        rows = store.list_sessions(latest_chat_first=True)
        assert [r["chat_id"] for r in rows] == ["newer", "older", "empty"]
        store.pop_last_turn("newer", role="assistant")
        rows = store.list_sessions(latest_chat_first=True)
        assert [r["chat_id"] for r in rows] == ["older", "newer", "empty"]
        assert [r["last_chat_ms"] for r in rows] == [1767312000000, 1767312000000, None]
    finally:
        store.close()


def test_window_jumps_by_number_and_keeps_visible_history_selected_on_refresh(tmp_path, monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    from unittest.mock import Mock

    from bridge.ui.pages import PagesMixin

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    root.withdraw()
    view = PagesMixin()
    view.store = SessionStore(tmp_path)
    view._history_source = lambda *_: "测试群"
    try:
        view._build_history_page(ttk.Frame(root))
        view._load_history_page(1)
        assert str(view.history_go["state"]) == "disabled" and "0 页" in view.history_page_number["text"]
        with view.store._db.attached(), view.store._db.write() as conn:
            for seq in range(1, 102):
                conversations.archive_row(conn, dict(chat_id="om_topic", seq=seq, lifecycle="retired",
                    chat_type="group", closed_at="2026-01-01", turns=[{"role": "user", "at": "2026-01-01", "text": str(seq)}]))
        view._load_history_page(1)
        assert "共 3 页" in view.history_page_number["text"] and "101 条" in view.history_page_number["text"]
        view.history_target.delete(0, tk.END)
        view.history_target.insert(0, "3")
        view.history_go.invoke()
        assert view._archive_number == 3 and len(view.history_tree.get_children()) == 1
        warn = Mock()
        monkeypatch.setattr("bridge.ui.pages.messagebox.showinfo", warn)
        for invalid in ("0", "4", "一", ""):
            view.history_target.delete(0, tk.END)
            view.history_target.insert(0, invalid)
            view._jump_history_page()
        assert view._archive_number == 3 and warn.call_count == 4
        view.history_prev.invoke()
        tree = view.history_tree
        chosen = tree.get_children()[0]
        tree.selection_set(chosen)
        root.update()
        before = view.history_body.get("1.0", tk.END)
        assert before.strip()
        getter = Mock(wraps=view.store.history_detail)
        monkeypatch.setattr(view.store, "history_detail", getter)
        view.store.upsert("new")
        view.store.append_turn("new", "user", "most recent")
        view.store.remove("new")
        view._load_history_page(2, keep_selection=True)
        root.update()
        assert tree.selection() == (chosen,) and view.history_body.get("1.0", tk.END) == before
        assert "102 条" in view.history_page_number["text"]
        getter.assert_not_called()
    finally:
        view.store.close()
        root.destroy()
