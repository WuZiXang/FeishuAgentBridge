"""卡片点击的回执先离开本机，静默一小段，才允许改卡片。

飞书要先收完点击回执，再接受卡片更新。回执和更新并行时，
客户端会把这次点击判失败（200671），选择其实已经记下。
已经进入 HTTP 的更新要先结束，回执才写上长连接。
还在等锁、请求还没发出的更新不等，点击一开始就丢掉。
卡片刚发出的一小段里也不要改它，避免和第一次点击叠在一起。
"""

from __future__ import annotations

import contextvars
import threading
import time
from typing import Any, Callable

# 回执写完后再等这么久，给飞书收完这次点击。这段时间里卡片更新都停着。
# 按钮在这段结束前还在。填表时网上通常没有更新，第一次点击后按钮还留着的时间就是这里。
ACK_QUIET_SEC = 0.3
# 回执写出去之前，最多等这么久，只等已经进入 HTTP 的那次更新。再晚就先回执。
ACK_HTTP_SEC = 0.8
# 卡片刚发出的这段时间里不改它。第一次点击常落在这里。
CARD_SETTLE_SEC = 1.0
# 旧测试还用这个上限等「已经占住、含等锁」的更新。点击回执不再用它。
ACK_INFLIGHT_SEC = 1.5
_ACK_WAIT_MARGIN_SEC = 3.0

_pending: contextvars.ContextVar[list[Callable[[], None]] | None] = contextvars.ContextVar(
    "feishu_card_updates",
    default=None,
)
# 正在写点击回执的那条线程。它如果等自己的回执，回执就永远写不出去。
_on_ack_thread: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "feishu_on_ack_thread",
    default=False,
)

_guard = threading.Lock()
_cond = threading.Condition(_guard)
_finish_lock = threading.Lock()
_gen = 0
_release = threading.Event()
_release.set()
_queued: list[Callable[[], None]] = []
# 已经决定要改卡片、还没改完的次数。含还在等锁、请求没发出的。
_committed = 0
# 已经调用更新接口、响应还没回来的次数。点击回执只等这个。
_on_wire = 0
_wire_seq = 0
_wire_ids: dict[int, str] = {}
_overlap_hold = 0
_finished_gen = 0
_sent_at: dict[str, float] = {}
_hold = threading.local()
_submit_seq = 0
_submit_logs: dict[int, dict[str, Any]] = {}
_submit_current: contextvars.ContextVar[int] = contextvars.ContextVar(
    "feishu_submit_seq",
    default=0,
)


def arm_card_updates() -> tuple[list[Callable[[], None]], contextvars.Token]:
    pending: list[Callable[[], None]] = []
    return pending, _pending.set(pending)


def disarm_card_updates(token: contextvars.Token) -> None:
    _pending.reset(token)


def defer_card_update(work: Callable[[], None]) -> bool:
    pending = _pending.get()
    if pending is None:
        return False
    pending.append(work)
    return True


def on_ack_thread() -> bool:
    return bool(_on_ack_thread.get())


def mark_ack_thread() -> contextvars.Token:
    return _on_ack_thread.set(True)


def unmark_ack_thread(token: contextvars.Token) -> None:
    _on_ack_thread.reset(token)


def begin_card_ack() -> int:
    """这次点击的回执还没被飞书收完。此间的卡片更新先等着。"""
    global _gen
    with _guard:
        _gen += 1
        gen = _gen
        _release.clear()
    return gen


def wait_card_ack() -> None:
    """改卡片之前等这次点击的回执静默结束。没有进行中的点击时马上返回。"""
    if _on_ack_thread.get():
        return
    seen = -1
    deadline = time.monotonic() + ACK_QUIET_SEC + _ACK_WAIT_MARGIN_SEC
    while not _release.is_set():
        with _guard:
            gen = _gen
        if gen != seen:
            seen = gen
            deadline = time.monotonic() + ACK_QUIET_SEC + _ACK_WAIT_MARGIN_SEC
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            with _guard:
                if _gen != seen:
                    pass
                elif _overlap_hold > 0 and not _release.is_set():
                    # 在途更新还没结束。这 4 秒不能自己放行。
                    step = ACK_QUIET_SEC + _ACK_WAIT_MARGIN_SEC
                    deadline = time.monotonic() + (step if step > 0 else 0.05)
                elif not _release.is_set():
                    _release.set()
                    return
                else:
                    return
            continue
        _release.wait(0.05 if remaining > 0.05 else remaining)


def reserve_card_update() -> bool:
    """占住一次卡片更新。点击已经开始就占不住，调用方等静默结束后再试。"""
    with _cond:
        if not _on_ack_thread.get() and not _release.is_set():
            return False
        global _committed
        _committed += 1
        _hold.depth = getattr(_hold, "depth", 0) + 1
        return True


def finish_card_update() -> None:
    """和 reserve_card_update 同一条线程上调用。"""
    with _cond:
        depth = getattr(_hold, "depth", 0)
        if depth <= 0:
            return
        _hold.depth = depth - 1
        global _committed
        _committed = max(0, _committed - 1)
        _cond.notify_all()


def note_card_sent(message_id: str) -> None:
    """这张卡片刚刚发出。短时间内不要改它。"""
    if message_id:
        _sent_at[message_id] = time.monotonic()


def wait_card_settled(message_id: str) -> None:
    """卡片刚发出时，更新先让开。点击线程不要调用。"""
    if not message_id or _on_ack_thread.get():
        return
    sent = _sent_at.get(message_id)
    if sent is None:
        return
    delay = CARD_SETTLE_SEC - (time.monotonic() - sent)
    if delay > 0:
        time.sleep(delay)


def begin_card_http(message_id: str = "") -> int:
    """更新请求已经发出。返回的记号交给 end_card_http，日志才能对上是哪张卡。"""
    global _on_wire, _wire_seq
    with _cond:
        _on_wire += 1
        _wire_seq += 1
        token = _wire_seq
        _wire_ids[token] = (message_id or "-")[:80]
        return token


def end_card_http(token: int | None = None) -> None:
    """和 begin_card_http 成对。没带记号时去掉最早的一条，给还在用旧调用的测试收尾。"""
    global _on_wire
    with _cond:
        _on_wire = max(0, _on_wire - 1)
        if token is not None:
            _wire_ids.pop(token, None)
        elif _wire_ids:
            _wire_ids.pop(min(_wire_ids))
        _cond.notify_all()


def card_http_inflight() -> list[str]:
    """当前已经进入 HTTP、响应还没回来的卡片。给点击回执日志看，不改变等待。"""
    with _cond:
        return [text for _, text in sorted(_wire_ids.items())]


def _wait_wire_clear() -> None:
    """等已经进入 HTTP 的更新结束。没有上限，给 overlapped 的延迟 patch 用。"""
    with _cond:
        while _on_wire > 0:
            _cond.wait()


def wait_card_http_idle(timeout: float | None = None) -> bool:
    """等已经进入 HTTP 的卡片更新结束。还没发出的不算。超时返回 False。"""
    limit = ACK_HTTP_SEC if timeout is None else timeout
    deadline = time.monotonic() + limit
    with _cond:
        while _on_wire > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _cond.wait(remaining)
        return True


def card_update_superseded() -> bool:
    """调用时已拿着飞书 HTTP 锁、更新请求还没发出。点击已开始就不要发了。"""
    if _on_ack_thread.get():
        return False
    with _cond:
        return not _release.is_set()


def wait_card_updates_idle(timeout: float | None = None) -> bool:
    """等已经占住的卡片更新结束。本线程自己占住的不算。超时返回 False。"""
    limit = ACK_INFLIGHT_SEC if timeout is None else timeout
    own = getattr(_hold, "depth", 0)
    deadline = time.monotonic() + limit
    with _cond:
        while _committed > own:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _cond.wait(remaining)
        return True


def finish_card_ack(
    gen: int,
    pending: list[Callable[[], None]] | None,
    *,
    overlapped: bool = False,
) -> None:
    """回执已经写上长连接。静默结束才放行更新，并跑这次点击排上的改卡片。

    overlapped 时，先等网上那次更新结束，再静默。这段时间里 4 秒超时不能放行。
    """
    global _overlap_hold
    jobs = list(pending or [])
    if pending is not None:
        pending.clear()
    if overlapped:
        with _guard:
            _overlap_hold += 1

    def run() -> None:
        try:
            if overlapped:
                _wait_wire_clear()
            delay = ACK_QUIET_SEC
            if delay > 0:
                time.sleep(delay)
        finally:
            _settle_card_ack(gen, jobs, overlapped=overlapped)

    threading.Thread(target=run, name="card_ack", daemon=True).start()


def _settle_card_ack(gen: int, jobs: list[Callable[[], None]], *, overlapped: bool) -> None:
    """最新一代做完才放行。旧一代在这之前只排队，不能看见别人设的开关就跑。"""
    global _overlap_hold, _finished_gen
    with _finish_lock:
        with _guard:
            if overlapped:
                _overlap_hold = max(0, _overlap_hold - 1)
            if _gen != gen:
                if _finished_gen >= _gen:
                    to_run = jobs
                else:
                    _queued.extend(jobs)
                    to_run = []
            else:
                extra = list(_queued)
                _queued.clear()
                to_run = extra + jobs
                _finished_gen = gen
                _release.set()
    for work in to_run:
        threading.Thread(target=work, name="card_ack", daemon=True).start()


def begin_form_submit_log(message_id: str, *, will_patch: bool) -> int:
    """记下这一次表单提交，返回序号。同一次点击的回执只改这一条。不在点击线程上调用则返回 0。"""
    global _submit_seq
    if not message_id or not _on_ack_thread.get():
        return 0
    with _guard:
        _submit_seq += 1
        seq = _submit_seq
        _submit_logs[seq] = {
            "t0": time.monotonic(),
            "will_patch": will_patch,
        }
    _submit_current.set(seq)
    return seq


def note_form_submit_ack(*, on_wire: bool, overlapped: bool) -> str:
    """回执已经决定写出。只改这一次点击自己的记录。没有后续 patch 时，这里拼出那一行日志。"""
    seq = _submit_current.get()
    if not seq:
        return ""
    with _guard:
        item = _submit_logs.get(seq)
        if item is None:
            return ""
        item["ack_ms"] = int((time.monotonic() - float(item["t0"])) * 1000)
        item["on_wire"] = on_wire
        item["overlapped"] = overlapped
        will_patch = bool(item["will_patch"])
        if will_patch:
            return ""
        _submit_logs.pop(seq, None)
    return _submit_log_line(item, code="", msg="")


def finish_form_submit_log(seq: int, status: str) -> str:
    """结案这一次提交的等待卡 patch。序号不对或已经结案则返回空串。"""
    if not seq:
        return ""
    with _guard:
        item = _submit_logs.pop(seq, None)
    if item is None:
        return ""
    if "ack_ms" not in item:
        item["ack_ms"] = int((time.monotonic() - float(item["t0"])) * 1000)
        item["on_wire"] = False
        item["overlapped"] = False
    if status == "sent":
        return _submit_log_line(item, code="0", msg="")
    if status == "skipped":
        return _submit_log_line(item, code="skipped", msg="已跳过")
    text = status.removeprefix("error:")
    code = ""
    msg = text
    marked = text.split("code=", 1)
    if len(marked) == 2:
        rest = marked[1]
        code = rest.split(" ", 1)[0]
        if "msg=" in rest:
            msg = rest.split("msg=", 1)[1].split(" log_id=", 1)[0]
    return _submit_log_line(item, code=code, msg=msg)


def _submit_log_line(item: dict[str, Any], *, code: str, msg: str) -> str:
    wire = "是" if item.get("on_wire") else "否"
    overlap = "是" if item.get("overlapped") else "否"
    return (
        f"表单提交 回执耗时={item.get('ack_ms', '')}ms "
        f"网上有更新={wire} overlapped={overlap} patch code={code} msg={msg}"
    )
