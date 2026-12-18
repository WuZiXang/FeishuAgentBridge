"""Retry confirmed backend cleanup separately from the transaction that retired the agent."""

import threading

_draining = threading.Lock()


def drain(store, runtime, log):
    if not runtime.started or not _draining.acquire(blocking=False):
        return
    try:
        for backend, agent in store.cleanup_jobs():
            if not store.cleanup_pending(backend, agent):
                continue
            try:
                outcome = runtime.delete(agent)
                if outcome in ("deleted", "archived", "not_found") or (
                    backend in ("codex", "antigravity") and outcome == agent
                ):
                    store.cleanup_done(backend, agent)
            except Exception as exc:
                log(f"旧对话清理待重试 agent_id={agent}: {exc}")
    finally:
        _draining.release()
