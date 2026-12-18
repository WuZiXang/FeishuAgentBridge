"""Offline backend and per-turn permission checks. No provider login is used."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bridge.antigravity.events import TurnState as AgyState
from bridge.antigravity.runtime import AntigravityRuntime, _handle_agent_request
from bridge.codex.events import TurnState, apply_event
from bridge.codex.runtime import CodexRuntime
from bridge.codex.toolhost import ToolHost
from bridge.codex.workspace import BRIDGE_MCP_NAME, agent_environment, workspace_mcp_specs
from bridge.config import AppConfig
from bridge.cursor.runtime import CursorRuntime
from bridge.cursor.tools import _interaction_tools
from bridge.router import RuntimeRouter


class RouterTests(unittest.TestCase):
    def test_only_selected_backend_runs_and_restarts(self):
        for selected in ("cursor", "codex", "antigravity"):
            with self.subTest(selected=selected):
                targets = {name: Mock(started=True, config=AppConfig(default_backend=selected))
                           for name in ("cursor", "codex", "antigravity")}
                router = RuntimeRouter(**targets, enabled=[selected])
                self.assertFalse(router.started)
                router.start()
                self.assertTrue(router.backend_ready(selected))
                router.send("read")
                self.assertTrue(targets[selected].send.call_args.kwargs["read_only"])
                router.send("edit", caps={"edit_other_files"})
                self.assertFalse(targets[selected].send.call_args.kwargs["read_only"])
                router.request_cancel("chat", wait=False)
                router.request_stop()
                self.assertFalse(router.started)
                router.stop()
                router.start()
                router.stop()
                self.assertEqual(targets[selected].start.call_count, 2)
                for name, target in targets.items():
                    if name != selected:
                        self.assertEqual(target.method_calls, [])

    def test_svn_write_requires_local_opt_in_and_both_capabilities(self):
        config = AppConfig(default_backend="codex")
        target = Mock(started=True, config=config)
        router = RuntimeRouter(None, target, enabled=["codex"])
        router.start()
        caps = {"edit_other_files", "svn_commit"}
        with (patch("bridge.router.svn_guard.enter", return_value=42) as enter,
              patch("bridge.router.svn_guard.leave") as leave):
            router.send("hi", caps=caps)
            self.assertFalse(enter.call_args.args[1])
            config.allow_svn_commit = True
            for missing in caps:
                router.send("hi", caps=caps - {missing})
                self.assertFalse(enter.call_args.args[1])
            router.send("hi", caps=caps, read_only=True)
            self.assertFalse(enter.call_args.args[1])
            target.send.side_effect = RuntimeError("stopped")
            with self.assertRaises(RuntimeError):
                router.send("hi", caps=caps)
            self.assertTrue(enter.call_args.args[1])
            self.assertEqual(leave.call_count, enter.call_count)
            leave.assert_called_with(42)

    def test_disabled_backend_rejected_on_new_and_resumed_sessions(self):
        target = Mock(started=True, config=AppConfig(default_backend="codex"))
        router = RuntimeRouter(None, target, enabled=["codex"])
        router.start()
        self.assertFalse(router.backend_ready("cursor"))
        with self.assertRaises(RuntimeError):
            router.send("hi", backend="cursor")
        with self.assertRaises(RuntimeError):
            router.send("hi", agent_id="antigravity:previous")
        router.send("hi", agent_id="codex:previous", backend="cursor")
        target.send.assert_called_once()
        router.stop()
        with self.assertRaises(RuntimeError):
            router.send("hi")

    def test_missing_default_executable_stops_partial_start(self):
        target = Mock(started=False, config=AppConfig(default_backend="codex"))
        router = RuntimeRouter(None, target, enabled=["codex"])
        with self.assertRaisesRegex(RuntimeError, "codex"):
            router.start()
        target.stop.assert_called_once()
        self.assertFalse(router.started)


class BackendTests(unittest.TestCase):
    def test_codex_sandbox_applies_before_resume_and_never_replays_started_turn(self):
        runtime = CodexRuntime(AppConfig())
        state = TurnState(thread_id="session", completed=True, messages=["OK"])
        with (patch.object(runtime, "binary", return_value=Path("codex")),
              patch.object(runtime._host, "start"),
              patch.object(runtime, "_run_process", return_value=(state, 0, "", "")) as execute):
            result = runtime.send("hi", caps={"edit_other_files"}, outbox=Path("output"))
            self.assertTrue(result["ok"])
            cmd = execute.call_args.args[0]
            self.assertEqual(cmd[1:6], ["exec", "--sandbox", "workspace-write", "--add-dir", "output"])
            runtime.send("hi", agent_id=result["agent_id"], caps=set())
            cmd = execute.call_args.args[0]
            self.assertEqual(cmd[1:6], ["exec", "--sandbox", "read-only", "resume", "session"])
            failed = TurnState()
            apply_event(failed, {"type": "turn.started"})
            execute.reset_mock()
            execute.return_value = (failed, 1, "private diagnostics", "")
            with self.assertRaisesRegex(RuntimeError, "退出码 1"):
                runtime.send("hi", agent_id=result["agent_id"])
            execute.assert_called_once()

    def test_cursor_drops_edit_tool_on_sender_change(self):
        runtime = CursorRuntime(AppConfig(model_id="example"))
        runtime._client = Mock()
        result = SimpleNamespace(status="finished", agent_id="example", result="OK")
        agent = Mock()
        agent.send.return_value.wait.return_value = result
        with (patch.object(runtime, "_open_agent", return_value=(agent, "example", False)) as opened,
              patch.object(runtime, "_runtime_log"), patch.object(runtime, "_consume_run", return_value=("", None))):
            runtime.send("hi", agent_id="example", caps={"edit_other_files"})
            self.assertIn("edit", opened.call_args.kwargs["tools"])
            runtime.send("hi", agent_id="example", caps=set())
            self.assertNotIn("edit", opened.call_args.kwargs["tools"])
            self.assertNotIn("shell", opened.call_args.kwargs["tools"])
            self.assertNotIn("force", agent.send.call_args.args[1].to_json().get("local", {}))
            self.assertTrue(runtime._local_options(Path(".")).auto_review)

    def test_agy_uses_acp_for_regular_and_external_turns(self):
        runtime = AntigravityRuntime(AppConfig())
        state = AgyState(session_id="example", messages=["OK"], completed=True)
        with (patch.object(runtime, "binary", return_value=Path("agy")),
              patch.object(runtime, "_state_dir", return_value=Path("profile")),
              patch.object(runtime._host, "start"),
              patch.object(runtime, "_run_acp_turn", return_value=(state, 0, "", "", False)) as execute):
            for read_only in (True, False):
                result = runtime.send("hi", caps={"edit_other_files"}, read_only=read_only)
                self.assertTrue(result["ok"])
                self.assertEqual(execute.call_args.kwargs["read_only"], read_only)
                self.assertEqual(execute.call_args.args[0][1:], [
                    "acp", "--gemini-dir", "profile", "--cli_dir_name", "feishu-bridge",
                    "--include-default-customizations=false",
                ])

    def test_agy_restricts_paths_and_denies_shell_in_editable_mode(self):
        root = Path.cwd().resolve()
        def decide(name, path, read_only, options=None):
            replies = []
            data = {"method": "session/request_permission", "id": 1, "params": {
                "toolCall": {"name": name, "args": {"path": str(path)}},
                "options": options or [{"kind": "allow_once", "optionId": "once"},
                                       {"kind": "reject_once", "optionId": "reject"}]}}
            _handle_agent_request(data, replies.append, workspace=root, read_only=read_only)
            return replies[0]["result"]["outcome"].get("optionId")
        self.assertEqual(decide("view_file", "notes.md", True), "once")
        from bridge.paths import CATALOG_PATH, ROOT
        from bridge.prompts import CATALOG_HINT
        self.assertIn(str(CATALOG_PATH), CATALOG_HINT)
        self.assertIn("AIWorkFlow/README.md", CATALOG_HINT)
        original = root
        root = ROOT / "tests"
        self.assertEqual(decide("view_file", CATALOG_PATH, True), "once")
        self.assertEqual(decide("view_file", ROOT / "README.md", True), "reject")
        self.assertEqual(decide("write_file", CATALOG_PATH, False), "reject")
        self.assertEqual(decide("list_dir", CATALOG_PATH.parent, True), "reject")
        root = original
        self.assertEqual(decide("run_command", "notes.md", False), "reject")
        self.assertEqual(decide("write_file", "notes.md", False), "once")
        self.assertEqual(decide("write_file", "notes.md", True), "reject")
        self.assertEqual(decide("write_file", root.parent / "notes.md", False), "reject")
        self.assertEqual(decide("write_file", ".cursor/mcp.json", False), "reject")
        self.assertIsNone(decide("view_file", "notes.md", True, [{"kind": "allow_always", "optionId": "yes"}]))


class ToolTests(unittest.TestCase):
    def test_workspace_programs_require_explicit_opt_in_and_write_access(self):
        workspace = Path.cwd()
        raw = json.dumps({"mcpServers": {
            "notes": {"command": "python", "args": ["${workspaceFolder}/notes.py"]},
            "remote": {"url": "https://example.invalid"},
            "off": {"command": "python", "disabled": True},
            BRIDGE_MCP_NAME: {"command": "ignored"},
        }})
        with patch.object(Path, "read_text", return_value=raw) as read:
            caps = {"edit_other_files"}
            for enabled, granted, restricted in [(False, caps, False), (True, set(), False), (True, caps, True)]:
                self.assertFalse(workspace_mcp_specs(workspace, enabled=enabled, caps=granted, restricted=restricted))
            read.assert_not_called()
            specs = workspace_mcp_specs(workspace, enabled=True, caps=caps, restricted=False)
            self.assertEqual(list(specs), ["notes"])
            self.assertEqual(specs["notes"]["args"], [str(workspace.resolve()) + "/notes.py"])

    def test_bridge_tool_lease_and_filtered_environment(self):
        host = ToolHost()
        with patch.object(host, "start"):
            token = host.open_turn(_interaction_tools({}, {"open_topic"}))
        status, reply = host.handle({"token": token, "op": "list"})
        self.assertEqual(status, 200)
        self.assertEqual([item["name"] for item in reply["tools"]], ["open_topic"])
        host.close_turn(token)
        self.assertEqual(host.handle({"token": token, "op": "list"})[0], 401)
        env = agent_environment({"CURSOR_API_KEY": "test", "FEISHU_APP_SECRET": "test", "PATH": "test"})
        self.assertEqual(env, {"PATH": "test"})
