"""Initialize, migrate or verify the local bridge's conversation data, offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import conversations as sql
from bridge.paths import DATA_DIR
from bridge.store import _blank_generation, _file_stem, _message_id_list
from bridge.system import single_instance

KNOWN = (
    set(_blank_generation("", 0, ""))
    | set(sql.LEDGERS)
    | {
        "model_backend",
        "has_prior_agent_turns",
        "last_message_at",
        "message_links",
        "history_cursor",
        "quote_cursor",
        "pending_aside",
    }
)
GLOBAL = "forgotten_agent_ids.json"
MARKER = ".session-migration"


def digest(value):
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("重复 JSON 字段 " + key)
        result[key] = value
    return result


def inventory(source):
    """Strictly decode original files. Return only normalized records and a byte manifest."""
    require(source.is_dir(), "缺少来源目录 " + str(source))
    records, registry, forgotten, hashes = {}, {}, set(), {}
    normalized = 0
    for path in sorted(source.glob("*.json")):
        raw = path.read_bytes()
        hashes[path.name] = hashlib.sha256(raw).hexdigest()
        doc = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_keys)
        if path.name == GLOBAL:
            require(isinstance(doc, dict) and set(doc) == {"agent_ids"}, "无效孤立 Agent 文件")
            names = doc["agent_ids"]
            require(
                isinstance(names, list) and all(isinstance(a, str) and a.strip() for a in names),
                "无效失效 Agent",
            )
            forgotten.update((a, "") for a in names)
            continue
        require(
            isinstance(doc, dict) and not (set(doc) - {"chat_id", "generations", "forgotten_agent_ids"}),
            f"{path.name}: 未映射的文档字段",
        )
        chat = doc["chat_id"]
        require(path.stem == _file_stem(chat) and chat not in registry, f"{path.name}: 会话标识冲突")
        gens = doc["generations"]
        require(isinstance(gens, list), f"{path.name}: generations 必须是数组")
        ids = doc.get("forgotten_agent_ids", [])
        require(
            isinstance(ids, list) and all(isinstance(a, str) and a.strip() for a in ids),
            f"{path.name}: 失效编号无效",
        )
        forgotten.update((a, chat) for a in ids)
        maximum, peer, active = 0, None, 0
        for g in gens:
            require(isinstance(g, dict) and not (set(g) - KNOWN), f"{path.name}: 未映射的代字段")
            seq, state = g.get("seq"), g.get("lifecycle")
            require(
                type(seq) is int and seq > 0 and (chat, seq) not in records, f"{path.name}: 代号无效或重复"
            )
            require(
                g.get("chat_id", chat) == chat and state in ("active", "retired"),
                f"{path.name}: 状态或编号冲突",
            )
            g.setdefault("chat_id", chat)
            g.setdefault("chat_type", "")
            g.setdefault("closed_at", "")
            require(state == "active" or bool(g["closed_at"]), f"{path.name}: 缺少关闭时间")
            for k in sql.LEDGERS:
                if k in g:
                    require(
                        isinstance(g[k], list) and all(isinstance(x, str) for x in g[k]),
                        f"{path.name}: {k} 格式错误",
                    )
                    fixed = _message_id_list(g[k])
                    normalized += int(fixed != g[k])
                    g[k] = fixed
            require(
                isinstance(g.get("turns", []), list) and all(isinstance(x, dict) for x in g.get("turns", [])),
                f"{path.name}: 消息无效",
            )
            records[(chat, seq)] = g
            maximum = max(maximum, seq)
            active += state == "active"
            peer = sql.peer_for(g) or peer
        require(active <= 1, f"{path.name}: 多个活动代")
        registry[chat] = (maximum, peer)
    return records, registry, forgotten, digest(hashes), normalized


def verify(directory, snapshot):
    records, registry, forgotten, fingerprint, normalized = snapshot
    counts = Counter()
    with closing(sql.connect(directory / "live.sqlite3", "ro")) as conn:
        hid = directory / "history/archive.sqlite3"
        conn.execute("ATTACH DATABASE ? AS history", (hid.resolve().as_uri() + "?mode=ro",))
        live = sql.identity(conn, "main", "live")
        require(
            sql.identity(conn, "history", "archive") == live and live[1] == fingerprint,
            "来源指纹或库标识不符",
        )
        for schema in ("main", "history"):
            require(
                conn.execute(f"PRAGMA {schema}.integrity_check").fetchall() == [("ok",)],
                f"{schema} 完整性错误",
            )
            require(not conn.execute(f"PRAGMA {schema}.foreign_key_check").fetchall(), f"{schema} 外键错误")
        actual_registry = {c: (s, p) for c, s, p in conn.execute("SELECT chat_id,max_seq,peer FROM registry")}
        require(actual_registry == registry, "会话登记、最大代号或私聊集合不符")
        require(
            set(conn.execute("SELECT agent_id,source FROM forgotten")) == forgotten, "失效 Agent 来源不符"
        )
        require(not conn.execute("SELECT 1 FROM cleanup LIMIT 1").fetchone(), "迁移产生意外清理任务")
        seen = set()
        for row in conn.execute("SELECT chat_id,seq,closed_at,chat_type,detail FROM history.archive"):
            key = row[:2]
            require(
                key in records and digest(sql.archive_record(row)) == digest(records[key]),
                f"归档校验失败 {key}",
            )
            seen.add(key)
            counts["archived"] += 1
        for chat, seq, attrs in conn.execute("SELECT chat_id,seq,attrs FROM active"):
            row = dict(json.loads(attrs), chat_id=chat, seq=seq)
            key = (chat, seq)
            if "turns" in row:
                row["turns"] = [
                    json.loads(t[0])
                    for t in conn.execute(
                        "SELECT body FROM turns WHERE chat_id=? AND seq=? ORDER BY position", key
                    )
                ]
            for kind in sql.LEDGERS:
                if kind in row:
                    row[kind] = [
                        r[0]
                        for r in conn.execute(
                            "SELECT message_id FROM ledger WHERE chat_id=? AND seq=? AND kind=? ORDER BY position",
                            (*key, kind),
                        )
                    ]
            require(
                key not in seen and key in records and digest(row) == digest(records[key]),
                f"活动记录校验失败 {key}",
            )
            counts["active"] += 1
            seen.add(key)
        require(seen == records.keys(), "代集合不符")
    return dict(
        chats=len(registry),
        active=counts["active"],
        archived=counts["archived"],
        messages=sum(len(g.get("turns", [])) for g in records.values()),
        forgotten_relations=len(forgotten),
        normalized_lists=normalized,
        source_sha256=fingerprint,
    )


def build(directory, snapshot):
    records, registry, forgotten, fingerprint, _ = snapshot
    sql.initialize(directory, fingerprint)
    db = sql.Conversations(directory)
    with closing(db.conn), db.attached(), db.write() as conn:
        for gen in records.values():
            if gen["lifecycle"] == "active":
                db.create(gen)
            else:
                sql.archive_row(conn, gen)
        conn.executemany(
            """INSERT INTO registry VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                          max_seq=excluded.max_seq,peer=excluded.peer""",
            ((chat, seq, peer) for chat, (seq, peer) in registry.items()),
        )
        conn.executemany("INSERT INTO forgotten VALUES (?,?)", sorted(forgotten))


def migrate(root, action):
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    target, original, marker = root / "conversations", root / "sessions", root / MARKER
    if action == "init":
        require(
            not target.exists() and not marker.exists() and not original.exists(), "此目录已有数据或切换标记"
        )
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp) / "conversations"
            sql.initialize(stage)
            stage.rename(target)
        return {"initialized": True}
    if not original.is_dir() and target.is_dir():
        with closing(sql.connect(target / "live.sqlite3", "ro")) as conn:
            fingerprint = sql.identity(conn, "main", "live")[1]
        require(len(fingerprint) == 64 and all(c in "0123456789abcdef" for c in fingerprint), "无迁移快照")
        original = root / ("sessions.before-sqlite-" + fingerprint[:16])
    snapshot = inventory(original)
    sealed = root / ("sessions.before-sqlite-" + snapshot[3][:16])
    require(original.parent == root and sealed.parent == root and target.parent == root, "切换路径无效")
    if action == "verify":
        return verify(target, snapshot)
    if action == "check":
        with tempfile.TemporaryDirectory(prefix="session-check-") as tmp:
            directory = Path(tmp) / "conversations"
            build(directory, snapshot)
            return verify(directory, snapshot)
    if target.exists() and not marker.exists():
        require(original == sealed, "正式库与未封存的旧目录同时存在，请核对切换状态")
        return verify(target, snapshot)
    if marker.exists():
        require(marker.read_text(encoding="ascii") == snapshot[3], "迁移停写后来源发生变化")
    else:
        with marker.open("x", encoding="ascii") as f:
            f.write(snapshot[3])
            f.flush()
            os.fsync(f.fileno())
    if not target.exists():
        with tempfile.TemporaryDirectory(prefix=".sessions-stage-", dir=root) as tmp:
            stage = Path(tmp) / "conversations"
            build(stage, snapshot)
            verify(stage, snapshot)
            stage.rename(target)
    result = verify(target, snapshot)
    if original != sealed:
        require(not sealed.exists(), "备份目录已经存在")
        original.rename(sealed)
    for path in sealed.glob("*.json"):
        path.chmod(0o444)
    marker.unlink()
    return {**result, "backup": str(sealed)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("init", "check", "apply", "verify"))
    p.add_argument("--data-dir", type=Path, default=DATA_DIR)
    args = p.parse_args()
    lock = args.data_dir.resolve() / "state/bridge.lock"
    writing = args.action in ("apply", "init")
    if writing and not single_instance.acquire(lock):
        p.exit(1, "数据目录仍由飞书桥或另一个迁移进程占用。\n")
    try:
        print(json.dumps(migrate(args.data_dir, args.action), ensure_ascii=False))
    finally:
        if writing:
            single_instance.release(lock)


if __name__ == "__main__":
    main()
