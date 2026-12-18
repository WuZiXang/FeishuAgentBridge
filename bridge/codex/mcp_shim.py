#!/usr/bin/env python3
"""codex 拉起的 MCP 进程。自己不做事，只把 tools/list 和 tools/call 转给飞书桥。

飞书侧的工具（确认清单、换工作区、读群历史等）要用到桥进程里这一轮的状态，
所以由桥在本机回环地址上开一个口子，这个进程带着这一轮的口令去问。只用标准库，不依赖桥的其它代码。
"""

import json
import os
import sys
import urllib.error
import urllib.request

URL = os.environ.get("FEISHU_BRIDGE_TOOL_URL", "")
TOKEN = os.environ.get("FEISHU_BRIDGE_TOOL_TOKEN", "")
# 读取较长群历史的超时应略长于后端工具超时。
CALL_TIMEOUT_SEC = 900


def ask_bridge(payload: dict, timeout: float) -> dict:
    body = json.dumps({**payload, "token": TOKEN}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        URL, data=body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST"
    )
    # 只连本机，不走系统代理。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def reply(request_id, result=None, error=None) -> None:
    message = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def text_result(text: str, failed: bool) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def handle(request: dict) -> None:
    request_id = request["id"]
    method = request.get("method")
    params = request.get("params") or {}
    if method == "initialize":
        reply(
            request_id,
            {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "feishu-bridge", "version": "1.0.0"},
            },
        )
        return
    if method == "ping":
        reply(request_id, {})
        return
    if method == "tools/list":
        try:
            tools = ask_bridge({"op": "list"}, 30).get("tools") or []
        except (OSError, ValueError, urllib.error.URLError) as exc:
            reply(request_id, error={"code": -32000, "message": f"飞书桥没有应答: {exc}"})
            return
        reply(request_id, {"tools": tools})
        return
    if method == "tools/call":
        try:
            answer = ask_bridge(
                {
                    "op": "call",
                    "name": params.get("name"),
                    "arguments": params.get("arguments") or {},
                    "call_id": str(request_id),
                },
                CALL_TIMEOUT_SEC,
            )
        except (OSError, ValueError, urllib.error.URLError) as exc:
            reply(request_id, text_result(f"飞书桥没有应答: {exc}", True))
            return
        reply(request_id, text_result(str(answer.get("text") or ""), bool(answer.get("failed"))))
        return
    reply(request_id, error={"code": -32601, "message": "Unknown method"})


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        stream.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        try:
            handle(request)
        except Exception as exc:  # 这一条出错不能让整个进程退出，否则后面的工具全没了。
            reply(request["id"], error={"code": -32603, "message": str(exc)})


if __name__ == "__main__":
    main()
