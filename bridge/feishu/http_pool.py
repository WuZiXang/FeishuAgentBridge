"""飞书 Open API 的同步请求按通道各用一条 HTTPS 连接。

lark_oapi 的 Transport.execute 每次调用 requests.request()，用完就关掉会话，
下一次补拉又要重新握手、重读证书。这里换成进程内的 Session，池子只连
open.feishu.cn 这一台。requests.Session 不能多线程同时用，所以同一条通道上的请求串行。

群补拉、发消息、进度卡和下载走主通道。单聊补拉走自己的通道，不跟群抢锁。
"""

from __future__ import annotations

import threading

import requests
from requests.adapters import HTTPAdapter

POOL_MAXSIZE = 4

_session: requests.Session | None = None
_p2p_session: requests.Session | None = None
_lock = threading.Lock()
_p2p_lock = threading.Lock()
_lane = threading.local()


def _open_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=2, pool_maxsize=POOL_MAXSIZE, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def shared_session() -> requests.Session:
    global _session
    if _session is None:
        _session = _open_session()
    return _session


def p2p_session() -> requests.Session:
    global _p2p_session
    if _p2p_session is None:
        _p2p_session = _open_session()
    return _p2p_session


def bind_p2p_transport() -> None:
    """当前线程之后的飞书请求走单聊补拉那条连接。"""
    _lane.p2p = True


def unbind_p2p_transport() -> None:
    _lane.p2p = False


def p2p_transport() -> bool:
    return bool(getattr(_lane, "p2p", False))


def install_lark_http_session() -> None:
    """换掉 SDK 的同步发送。重复调用没有效果。"""
    from lark_oapi.core.const import UTF_8
    from lark_oapi.core.http import transport as transport_mod
    from lark_oapi.core.json import JSON
    from lark_oapi.core.log import logger
    from lark_oapi.core.model import RawResponse, RequestOption
    from requests_toolbelt import MultipartEncoder

    transport = transport_mod.Transport
    if getattr(transport, "_feishu_session_patched", False):
        return

    def execute(conf, req, option=None):
        if option is None:
            option = RequestOption()
        url = transport_mod._build_url(conf.domain, req.uri, req.paths)
        headers = transport_mod._build_header(req, option, conf)
        data = req.body
        if data is not None and not isinstance(data, MultipartEncoder):
            data = JSON.marshal(req.body).encode(UTF_8)
        lock, session = (_p2p_lock, p2p_session()) if p2p_transport() else (_lock, shared_session())
        with lock:
            response = session.request(
                str(req.http_method.name),
                url,
                headers=req.headers,
                params=req.queries,
                data=data,
                timeout=conf.timeout,
            )
        logger.debug(
            f"{str(req.http_method.name)} request completed with status {response.status_code}, "
            f"headers_count: {len(headers)}, "
            f"params_count: {len(req.queries)}, "
            f"body_present: {data is not None}"
        )
        resp = RawResponse()
        resp.status_code = response.status_code
        resp.headers = dict(response.headers)
        resp.content = response.content
        return resp

    transport.execute = staticmethod(execute)
    transport._feishu_session_patched = True
