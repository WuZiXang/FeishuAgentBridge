from __future__ import annotations

from typing import Callable, TypeVar

T = TypeVar("T")


def call_feishu(owner: object, call: Callable[[], T]) -> T:
    """串行调用飞书 HTTP。不占用点击回执读取代数用的那把锁。

    单聊补拉线程用自己的锁。群补拉和发消息仍用原来那把，两条路互不等待。
    """
    from bridge.feishu.http_pool import p2p_transport

    name = "_p2p_http_lock" if p2p_transport() else "_http_lock"
    lock = getattr(owner, name, None)
    if lock is None:
        return call()
    with lock:
        return call()
