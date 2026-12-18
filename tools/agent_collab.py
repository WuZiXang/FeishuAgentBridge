"""通过飞书桥 POST /v1/turns 提交 Cursor、Codex 或 Antigravity 协作任务，默认只读。"""

from __future__ import annotations

import argparse
import json
import sys
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge.config import BACKENDS, is_preset_workspace, read_local_api_token
from bridge.external import (
    ANTIGRAVITY_EFFORTS,
    EFFORT_BACKENDS,
    EXTERNAL_MODES,
    MAX_BODY_BYTES,
    validate_backend,
    validate_effort,
    validate_label,
    validate_mode,
    validate_model,
)
from bridge.paths import CONFIG_PATH


class TurnIncompleteError(RuntimeError):
    """后端返回了非完成状态（取消/超时/失败），但可能已产出部分正文。"""

    def __init__(self, message: str, *, partial: str = "") -> None:
        super().__init__(message)
        self.partial = partial


def submit(
    host: str,
    port: int,
    token: str,
    target: str,
    workspace: Path | str | None,
    prompt: str,
    *,
    label: str,
    mode: str = "readonly",
    chat_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    checked_target = validate_backend(target, required=True)
    checked_mode = validate_mode(mode)
    if checked_mode == "editable" and workspace is None:
        raise ValueError("可修改模式每轮都必须显式指定 --workspace")
    checked_label = validate_label(label, required=True, reject_placeholders=True)
    checked_model = validate_model(model)
    checked_effort = validate_effort(effort, backend=checked_target)
    assert checked_target is not None and checked_label is not None
    if checked_target not in EFFORT_BACKENDS and checked_effort is not None:
        raise ValueError("--effort 仅支持 --target codex 或 antigravity")
    if chat_id is not None:
        actual_chat_id = chat_id.strip()
        if not actual_chat_id:
            raise ValueError("--chat-id 不能为空，省略该参数才会自动生成新会话")
    else:
        actual_chat_id = f"collab-{checked_target}-{uuid4().hex[:12]}"

    workspace_value: str | None = None
    if workspace is not None:
        if isinstance(workspace, Path):
            workspace_value = str(workspace.resolve())
        else:
            raw_ws = workspace.strip()
            if not raw_ws:
                raise ValueError("--workspace 不能为空")
            workspace_value = raw_ws if is_preset_workspace(raw_ws) else str(Path(raw_ws).resolve())

    header = "需要子 Agent 时使用内置工具，失败请报告原因，禁止打开桌面窗口。"
    if workspace_value is not None:
        header = f"本轮任务的工程目录：{workspace_value}\n" + header
    full_prompt = f"{header}\n\n{prompt}"
    body: dict[str, object] = {
        "token": token,
        "chat_id": actual_chat_id,
        "backend": checked_target,
        "mode": checked_mode,
        "label": checked_label,
        "prompt": full_prompt,
    }
    if workspace_value is not None:
        body["workspace"] = workspace_value
    if checked_model is not None:
        body["model"] = checked_model
    if checked_effort is not None:
        body["effort"] = checked_effort
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_BODY_BYTES:
        raise ValueError("任务和材料合计超过请求上限 1 MiB")
    route = "/v1/turns"
    connection = HTTPConnection(host, port, timeout=None)
    try:
        connection.request("POST", route, payload, {"Content-Type": "application/json; charset=utf-8"})
        response = connection.getresponse()
        if response.status == 404:
            raise RuntimeError(f"HTTP 404：该飞书桥尚未加载 {route}")
        try:
            result = json.loads(response.read())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"{route} 返回 HTTP {response.status}，响应不是 JSON") from exc
        if not isinstance(result, dict):
            raise RuntimeError(f"{route} 返回了无效的响应")
        if response.status != 200 or not result.get("ok"):
            code = str(result.get("error") or "").strip()
            detail = str(result.get("message") or "请求失败")
            code_text = f" ({code})" if code else ""
            raise RuntimeError(f"HTTP {response.status}{code_text}：{detail}")
        if result.get("chat_id") != actual_chat_id:
            raise RuntimeError("返回的会话编号与请求不一致")
        actual_backend = result.get("backend")
        if actual_backend != checked_target:
            raise RuntimeError(
                f"飞书桥版本过旧或实际执行后端不一致（期望 {checked_target}，返回 {actual_backend or '未返回'}），请重启或更新飞书桥"
            )
        # 旧桥忽略未知字段，实际只能只读。不能把这种返回当成已执行修改。
        if result.get("mode", "readonly") != checked_mode:
            raise RuntimeError(
                f"飞书桥版本过旧或执行模式不一致（期望 {checked_mode}，返回 {result.get('mode') or '未返回'}），请重启或更新飞书桥"
            )
        if workspace_value is not None:
            actual_ws = result.get("workspace")
            if not isinstance(actual_ws, str) or not actual_ws.strip():
                raise RuntimeError("飞书桥未返回实际执行工作区，请重启或更新飞书桥")
        text = result.get("result")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("桥没有返回本轮结果")
        status = str(result.get("status") or "finished")
        if status not in ("finished", "success"):
            raise TurnIncompleteError(f"本轮未正常完成（status={status}）", partial=text)
        return text
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=BACKENDS, required=True, help="接手任务的后端（必填）")
    parser.add_argument("--label", required=True, help="本次调用的具体用途标签，1~32 字，禁止缺省或占位词")
    parser.add_argument("--mode", choices=EXTERNAL_MODES, default="readonly",
                        help="本轮文件权限，readonly 只读（默认），editable 可修改工作区文件。续聊需重新指定")
    parser.add_argument("--chat-id", help="会话编号（续聊/循环审核每轮沿用同一编号；省略则自动生成新会话）")
    parser.add_argument("--model", help="可选指定模型 ID（Antigravity 默认沿用桥配置；续聊省略沿用本会话模型）")
    parser.add_argument("--effort", help="可选思考强度（Codex: low/medium/high/xhigh/max/ultra；Antigravity: low/medium/high/xhigh/max）")
    parser.add_argument("--task", required=True, help="任务、协作/循环审核规则和预期结果")
    parser.add_argument(
        "--workspace",
        default=None,
        help="任务工程目录或预设别名。editable 每轮必填。只读单次新建默认当前目录，续聊可沿用已绑定目录",
    )
    parser.add_argument("--input", metavar="FILE", help="附加 UTF-8 文本，- 表示从标准输入读取")
    args = parser.parse_args()
    try:
        if args.chat_id is not None and not args.chat_id.strip():
            raise ValueError("--chat-id 不能为空，省略该参数才会自动生成新会话")
        workspace: Path | str | None
        if args.workspace is not None:
            raw_ws = str(args.workspace).strip()
            if not raw_ws:
                raise ValueError("--workspace 不能为空")
            if is_preset_workspace(raw_ws):
                workspace = raw_ws
            else:
                resolved = Path(raw_ws).resolve()
                if not resolved.is_dir():
                    raise ValueError(f"工作目录不存在：{resolved}")
                workspace = resolved
        elif args.mode == "editable":
            raise ValueError("可修改模式每轮都必须显式指定 --workspace")
        elif args.chat_id is None:
            resolved = Path.cwd().resolve()
            if not resolved.is_dir():
                raise ValueError(f"工作目录不存在：{resolved}")
            workspace = resolved
        else:
            workspace = None
        prompt = args.task.strip()
        if not prompt:
            raise ValueError("--task 不能为空")
        label = validate_label(args.label, required=True, reject_placeholders=True)
        model = validate_model(args.model)
        effort = validate_effort(args.effort, backend=args.target)
        assert label is not None
        if args.target not in EFFORT_BACKENDS and effort is not None:
            raise ValueError("--effort 仅支持 --target codex 或 antigravity")
        if args.target == "antigravity" and effort is not None and effort not in ANTIGRAVITY_EFFORTS:
            raise ValueError("Antigravity 的 --effort 须为 low、medium、high、xhigh 或 max")
        if args.input:
            if args.input == "-":
                raw = sys.stdin.buffer.read(MAX_BODY_BYTES + 1)
            else:
                with Path(args.input).open("rb") as stream:
                    raw = stream.read(MAX_BODY_BYTES + 1)
            if len(raw) > MAX_BODY_BYTES:
                raise ValueError("材料超过请求上限 1 MiB")
            prompt += "\n\n参考材料：\n" + raw.decode("utf-8-sig")
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        host = config.get("local_api_host")
        token = read_local_api_token(editable=args.mode == "editable")
        if not host or not config.get("local_api_port") or not token:
            raise ValueError("请先配置飞书桥外部检查接口的地址、端口和密钥")
        if host != "127.0.0.1":
            raise ValueError("本机协作只允许连接 127.0.0.1")
        result = submit(
            host,
            int(config["local_api_port"]),
            token,
            args.target,
            workspace,
            prompt,
            label=label,
            mode=args.mode,
            chat_id=args.chat_id,
            model=model,
            effort=effort,
        )
        print(result)
        return 0
    except KeyboardInterrupt:
        return 130
    except TurnIncompleteError as exc:
        if exc.partial:
            print(exc.partial)
        print(f"Agent 协作失败：{exc}", file=sys.stderr)
        return 1
    except (OSError, HTTPException, ValueError, RuntimeError) as exc:
        print(f"Agent 协作失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
