"""局域网上的统一外部检查接口：POST /v1/turns 按轮选择只读或可修改，GET /v1/ready 看桥是否在听。

同步接口：一次 POST 等到这一轮结束才返回。调用方断开连接，或桥停止监听，就取消这一轮。
"""

from __future__ import annotations

import hmac
import json
import select
import socket
import threading
from collections import Counter
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from bridge.config import AppConfig, read_local_api_token
from bridge.external import (
    MAX_BODY_BYTES,
    validate_backend,
    validate_effort,
    validate_label,
    validate_mode,
    validate_model,
    validate_workspace,
)
from bridge.external.turn import (
    CHAT_ID_RE,
    ExternalBusy,
    ExternalConflict,
    ExternalInvalid,
    ExternalNotReady,
    ExternalTurnResult,
    ExternalTurns,
)
from bridge.router import RuntimeRouter

DISCONNECT_CHECK_SEC = 1.0

LogFn = Callable[[str], None]


class LocalApi:
    def __init__(
        self,
        config: AppConfig,
        turns: ExternalTurns,
        runtime: RuntimeRouter,
        log: LogFn | None = None,
    ) -> None:
        self.config = config
        self.turns = turns
        self.runtime = runtime
        self._log = log or (lambda _msg: None)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._accepting = False
        self._active: Counter[str] = Counter()
        self._active_stops: set[threading.Event] = set()
        self._active_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stopping_server = False
        self._stop_inflight: tuple[threading.Event, list[str]] | None = None

    def _safe_log(self, message: str) -> None:
        try:
            self._log(message)
        except Exception:
            pass

    @property
    def address(self) -> tuple[str, int] | None:
        server = self._server
        return server.server_address[:2] if server is not None else None

    @property
    def accepting(self) -> bool:
        return self._accepting

    def ready(self, backend: str | None = None) -> bool:
        if not self._accepting:
            return False
        if backend is None:
            return bool(self.runtime.started)
        checker = getattr(self.runtime, "backend_ready", None)
        if callable(checker):
            return bool(checker(backend))
        return bool(self.runtime.started) if backend == "cursor" else False

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._server is not None or self._stopping_server:
                return
        if not read_local_api_token():
            self._log("secrets.json 里没有 local_api_token，外部检查接口不开")
            return
        host, port = self.config.local_api_host, self.config.local_api_port
        if not host or not port:
            raise RuntimeError("secrets.json 里有 local_api_token，但 config.json 缺少 local_api_host 或 local_api_port")
        server = ThreadingHTTPServer((host, port), _handler_for(self))
        server.daemon_threads = True
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="local_api",
            daemon=True,
        )
        with self._lifecycle_lock:
            if self._server is not None or self._stopping_server:
                try:
                    server.server_close()
                except OSError:
                    pass
                return
            self._accepting = True
            self._server = server
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                self._accepting = False
                self._server = None
                self._thread = None
                try:
                    server.server_close()
                except OSError:
                    pass
                raise
        bound_host, bound_port = server.server_address[:2]
        self._log(f"外部检查接口已开：POST http://{bound_host}:{bound_port}/v1/turns ，GET /v1/ready")

    def stop(self) -> None:
        wait_pair: tuple[threading.Event, list[str]] | None = None
        stop_event: threading.Event | None = None
        shared_errors: list[str] = []
        with self._lifecycle_lock:
            self._accepting = False
            if self._stop_inflight is not None:
                wait_pair = self._stop_inflight
                server = None
                thread = None
            else:
                server = self._server
                thread = self._thread
                if server is not None:
                    self._server = None
                    self._thread = None
                    self._stopping_server = True
                    stop_event = threading.Event()
                    self._stop_inflight = (stop_event, shared_errors)
        if wait_pair is not None:
            done_event, inflight_errors = wait_pair
            done_event.wait()
            if inflight_errors:
                raise RuntimeError("；".join(inflight_errors))
            return
        cancel_ok = False
        shutdown_ok = False
        close_ok = False
        try:
            with self._active_lock:
                running = [chat_id for chat_id, count in self._active.items() if count > 0]
                stops = list(self._active_stops)
            for event in stops:
                event.set()
            for chat_id in running:
                try:
                    self.runtime.request_cancel(chat_id)
                except Exception as exc:
                    msg = f"取消外部检查回合失败 chat_id={chat_id}: {exc}"
                    self._safe_log(msg)
                    shared_errors.append(msg)
            cancel_ok = True
        finally:
            if not cancel_ok and not shared_errors:
                shared_errors.append("取消外部检查活跃回合被中断")
            if server is not None:
                try:
                    try:
                        if thread is not None and thread.is_alive():
                            server.shutdown()
                        shutdown_ok = True
                    except Exception as exc:
                        msg = f"停止外部检查服务循环失败: {exc}"
                        self._safe_log(msg)
                        shared_errors.append(msg)
                    try:
                        server.server_close()
                        close_ok = True
                    except Exception as exc:
                        msg = f"关闭外部检查监听套接字失败: {exc}"
                        self._safe_log(msg)
                        shared_errors.append(msg)
                finally:
                    # 使用正向完成标记：即使遭遇 KeyboardInterrupt 等 BaseException 也能准确恢复重试登记并唤醒等待者。
                    retry_needed = (not shutdown_ok and thread is not None and thread.is_alive()) or (not close_ok)
                    if retry_needed and not shared_errors:
                        shared_errors.append("外部检查接口停止未完成或被中断，请重试停止")
                    try:
                        with self._lifecycle_lock:
                            self._stopping_server = False
                            self._stop_inflight = None
                            if retry_needed and self._server is None:
                                self._server = server
                                self._thread = thread
                    finally:
                        if stop_event is not None:
                            stop_event.set()
                    if not retry_needed:
                        self._safe_log("外部检查接口已关")
        if shared_errors:
            raise RuntimeError("；".join(shared_errors))

    def _track(self, chat_id: str, delta: int, stop_event: threading.Event | None = None) -> None:
        with self._active_lock:
            self._active[chat_id] += delta
            if self._active[chat_id] <= 0:
                del self._active[chat_id]
            if stop_event is not None:
                if delta > 0:
                    self._active_stops.add(stop_event)
                else:
                    self._active_stops.discard(stop_event)


def _is_local_peer(connection: socket.socket, peer: str) -> bool:
    # 只依据实际 TCP 连接判断本机，地址不可用时不授予本机权限。
    try:
        return peer == connection.getsockname()[0]
    except OSError:
        return False


def _handler_for(api: LocalApi) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FeishuBridge"

        def log_message(self, _format: str, *_args: Any) -> None:
            # 默认写 stderr；pythonw 下没有 stderr。请求日志由下面自己写进窗口。
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def _fail(self, status: int, chat_id: str, error: str, message: str) -> None:
            self._send_json(status, {"ok": False, "chat_id": chat_id, "error": error, "message": message})

        def _client_gone(self) -> bool:
            sock = self.connection
            try:
                readable, _, _ = select.select([sock], [], [], 0)
                if not readable:
                    return False
                return sock.recv(1, socket.MSG_PEEK) == b""
            except (OSError, ValueError):
                return True

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path != "/v1/ready":
                self._fail(404, "", "not_found", "只有 GET /v1/ready")
                return
            query = parse_qs(parsed.query, keep_blank_values=True)
            if "backend" not in query:
                if api.ready():
                    self._send_json(200, {"ok": True})
                else:
                    self._fail(503, "", "not_ready", "桥没有在监听")
                return
            raw_backend = query["backend"][0] if query["backend"] else ""
            try:
                target = validate_backend(raw_backend, required=True)
            except ValueError as exc:
                self._fail(400, "", "invalid", str(exc))
                return
            assert target is not None
            if api.ready(target):
                self._send_json(200, {"ok": True, "backend": target})
            elif not api.accepting:
                self._fail(503, "", "not_ready", "桥没有在监听")
            else:
                self._fail(503, "", "not_ready", f"{target} 后端不可用")

        def do_POST(self) -> None:
            route = self.path.split("?", 1)[0]
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            # 头和正文可能分开发送。先读完限额内的正文，避免 Windows 在返回 404 时重置连接。
            raw = self.rfile.read(length) if 0 < length <= MAX_BODY_BYTES else None
            if route != "/v1/turns":
                self._fail(404, "", "not_found", "只有 POST /v1/turns")
                return
            if raw is None:
                self._fail(400, "", "invalid", "正文为空或超过 1MB")
                return
            peer = self.client_address[0]
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._fail(400, "", "invalid", "正文不是 UTF-8 的 JSON")
                return
            if not isinstance(body, dict):
                self._fail(400, "", "invalid", "正文必须是 JSON 对象")
                return
            chat_id = body.get("chat_id") if isinstance(body.get("chat_id"), str) else ""
            token = body.get("token") if isinstance(body.get("token"), str) else ""
            # 选密钥和执行使用同一校验结果。非法值也要鉴权后才返回参数错误。
            mode_error = ""
            try:
                mode = validate_mode(body.get("mode"))
            except ValueError as exc:
                mode, mode_error = "readonly", str(exc)
            expected = read_local_api_token(
                editable=mode == "editable", local=_is_local_peer(self.connection, peer)
            )
            if not expected or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
                api._log(f"外部检查密钥不对，已拒绝 来自 {peer} chat_id={chat_id or '-'}")
                self._fail(401, chat_id, "unauthorized", "密钥不对")
                return
            if mode_error:
                self._fail(400, chat_id, "invalid", mode_error)
                return
            prompt = body.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                self._fail(400, chat_id, "invalid", "prompt 不能为空")
                return
            if not CHAT_ID_RE.fullmatch(chat_id):
                self._fail(400, chat_id, "invalid", "chat_id 只能用字母、数字和 _ . : -，1 到 64 个字符")
                return
            try:
                backend = validate_backend(body.get("backend"), required=False)
                label = validate_label(body.get("label"), required=False, reject_placeholders=False)
                model = validate_model(body.get("model"))
                effort = validate_effort(body.get("effort"), backend=backend)
                workspace = validate_workspace(body.get("workspace"))
            except ValueError as exc:
                self._fail(400, chat_id, "invalid", str(exc))
                return
            if not api.accepting:
                self._fail(503, chat_id, "not_ready", "桥没有在监听")
                return
            stop_event = threading.Event()
            cancel_lock = threading.Lock()
            # 0=未拿到会话锁，1=当前轮次持有锁正在运行，2=当前轮次即将释放锁。
            turn_state = [0]

            def mark_active() -> None:
                with cancel_lock:
                    turn_state[0] = 1

            def finish_turn() -> None:
                with cancel_lock:
                    turn_state[0] = 2

            key = api.turns.conv_id(chat_id)
            run = partial(
                api.turns.run,
                chat_id,
                prompt.strip(),
                backend=backend,
                mode=mode,
                label=label,
                model=model,
                effort=effort,
                workspace=workspace,
                stop_event=stop_event,
                on_acquired=mark_active,
                on_before_release=finish_turn,
            )
            api._log(
                f"外部检查请求 chat_id={chat_id} [{label or '-'}] backend={backend or 'default'} "
                f"mode={mode} 来自 {peer}，{len(prompt)} 字"
            )
            self._run(chat_id, key, run, peer, stop_event, cancel_lock, turn_state, echo_mode="mode" in body)

        def _run(
            self,
            chat_id: str,
            key: str,
            run: Callable[[], ExternalTurnResult],
            peer: str,
            stop_event: threading.Event,
            cancel_lock: threading.Lock,
            turn_state: list[int],
            *,
            echo_mode: bool,
        ) -> None:
            outcome: dict[str, Any] = {}

            def work() -> None:
                try:
                    outcome["result"] = run()
                except Exception as exc:
                    outcome["error"] = exc

            worker = threading.Thread(target=work, name=f"external_{chat_id[-8:]}", daemon=True)
            api._track(key, 1, stop_event)
            dropped = ""
            cancel_accepted = False
            try:
                worker.start()
                while worker.is_alive():
                    worker.join(DISCONNECT_CHECK_SEC)
                    if not worker.is_alive() or cancel_accepted:
                        continue
                    if not dropped:
                        if self._client_gone():
                            dropped = "client"
                        elif not api.accepting:
                            dropped = "stopping"
                        if dropped:
                            stop_event.set()
                            reason = "调用方断开了连接" if dropped == "client" else "桥正在停止"
                            api._log(f"外部检查 chat_id={chat_id} {reason}，正在取消这一轮")
                    if dropped:
                        with cancel_lock:
                            if turn_state[0] == 1:
                                cancel_accepted = api.runtime.request_cancel(key)
                            elif turn_state[0] == 2:
                                cancel_accepted = True
            finally:
                api._track(key, -1, stop_event)
            result = outcome.get("result")
            error = outcome.get("error")
            if not dropped and stop_event.is_set() and not (result is not None and result.ok):
                dropped = "stopping" if not api.accepting else "client"
            if isinstance(error, ExternalBusy):
                api._log(f"外部检查 chat_id={chat_id} 正忙，已拒绝 来自 {peer}")
                self._fail(409, chat_id, "busy", str(error))
            elif isinstance(error, ExternalInvalid):
                api._log(f"外部检查 chat_id={chat_id} 参数无效 来自 {peer}: {error}")
                self._fail(400, chat_id, "invalid", str(error))
            elif isinstance(error, ExternalConflict):
                api._log(f"外部检查 chat_id={chat_id} 冲突({error.code}) 来自 {peer}: {error}")
                self._fail(409, chat_id, error.code, str(error))
            elif isinstance(error, ExternalNotReady):
                api._log(f"外部检查 chat_id={chat_id} 后端未就绪 来自 {peer}: {error}")
                self._fail(503, chat_id, "not_ready", str(error))
            elif dropped == "client":
                return
            elif dropped == "stopping" and not (result is not None and result.ok):
                self._fail(503, chat_id, "not_ready", "桥正在停止，这一轮已取消")
            elif error is not None:
                self._fail(500, chat_id, "failed", api.turns.redact(str(error)))
            else:
                assert result is not None
                payload: dict[str, Any] = {
                    "ok": True,
                    "chat_id": chat_id,
                    "backend": result.backend,
                    "label": result.label,
                    "model": result.model,
                    "workspace": result.workspace,
                    "status": result.status,
                    "result": result.text,
                }
                if result.effort:
                    payload["effort"] = result.effort
                if echo_mode:
                    payload["mode"] = result.mode
                self._send_json(200, payload)

    return Handler
