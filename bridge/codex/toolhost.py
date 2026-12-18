"""给 codex 那边的 MCP 进程开的本机口子。

每一轮登记一份工具和一个随机口令，这一轮结束就注销。只监听 127.0.0.1，口令不对一律拒绝。
工具本身和 Cursor 后端是同一份（bridge.cursor.tools），这里只换了调用入口。
"""

from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Callable, Mapping

MAX_BODY_BYTES = 4 * 1024 * 1024


class ToolHost:
    def __init__(self, log: Callable[[str], None] | None = None, *, label: str = "Codex") -> None:
        self._log = log or (lambda _msg: None)
        self._label = (label or "Codex").strip() or "Codex"
        self._lock = threading.Lock()
        self._turns: dict[str, Mapping[str, Any]] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        server = self._server
        if server is None:
            return ""
        return f"http://127.0.0.1:{server.server_address[1]}/"

    def start(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            host = self

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *_args: Any) -> None:  # 不往控制台刷访问日志
                    return

                def do_POST(self) -> None:
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = 0
                    if length <= 0 or length > MAX_BODY_BYTES:
                        self._send(400, {"error": "bad_length"})
                        return
                    try:
                        payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        self._send(400, {"error": "bad_json"})
                        return
                    status, body = host.handle(payload if isinstance(payload, dict) else {})
                    self._send(status, body)

                def _send(self, status: int, body: dict[str, Any]) -> None:
                    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.daemon_threads = True
            self._server = server
            self._thread = threading.Thread(
                target=server.serve_forever, name=f"{self._label.lower()}_toolhost", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            server, self._server = self._server, None
            self._turns.clear()
        if server is not None:
            server.shutdown()
            server.server_close()

    def open_turn(self, tools: Mapping[str, Any]) -> str:
        """登记这一轮的工具，返回这一轮的口令。"""
        self.start()
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._turns[token] = tools
        return token

    def close_turn(self, token: str) -> None:
        with self._lock:
            self._turns.pop(token, None)

    def handle(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        token = str(payload.get("token") or "")
        with self._lock:
            tools = self._turns.get(token) if token else None
        if tools is None:
            return 401, {"error": "unauthorized"}
        op = str(payload.get("op") or "")
        if op == "list":
            return 200, {
                "tools": [
                    {
                        "name": name,
                        "description": str(getattr(tool, "description", "") or ""),
                        "inputSchema": getattr(tool, "input_schema", None) or {"type": "object", "properties": {}},
                    }
                    for name, tool in tools.items()
                ]
            }
        if op != "call":
            return 400, {"error": "bad_op"}
        name = str(payload.get("name") or "")
        tool = tools.get(name)
        if tool is None:
            return 200, {"text": f"没有这个工具：{name}", "failed": True}
        arguments = payload.get("arguments")
        context = SimpleNamespace(tool_call_id=str(payload.get("call_id") or ""))
        try:
            text = tool.execute(arguments if isinstance(arguments, dict) else {}, context)
        except Exception as exc:
            self._log(f"{self._label} 调用工具 {name} 出错: {exc}")
            return 200, {"text": f"工具 {name} 出错：{exc}", "failed": True}
        return 200, {"text": "" if text is None else str(text), "failed": False}
