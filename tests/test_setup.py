"""Offline first-run and least-privilege checks. No network or model calls."""
from contextlib import ExitStack
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bridge import config
from bridge.permissions import Permissions
from bridge.prompts import TurnFacts, turn_context
from bridge.system.processes import ProcInfo, is_carried_mcp
from bridge.store import SessionStore


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = tmp / "app"
        self.root.mkdir()
        self.allowed = tmp / "allowed"
        self.allowed.mkdir()
        self.secret = self.root / "secrets.json"
        self.path = self.root / "config.json"
        self.stack.enter_context(patch.object(config, "CONFIG_PATH", self.path))
        self.stack.enter_context(patch.object(config, "SECRETS_PATH", self.secret))
        self.record = dict(workspace=str(self.allowed), owner_open_ids=["ou_owner"], bot_name="Demo",
                           default_backend="codex")
        self.write()
        self.secret.write_text(json.dumps(dict(app_id="cli_demo", app_secret="example-secret")))

    def write(self):
        self.path.write_text(json.dumps(self.record))

    def test_single_backend_no_cursor(self):
        cfg = config.load_config()
        cfg.validate_for_start()
        self.assertEqual(cfg.enabled_backends, ["codex"])
        self.assertFalse(cfg.allowed_chat_ids)
        self.assertFalse(cfg.workspace_mcp)
        self.assertFalse(cfg.allow_svn_commit)
        self.assertFalse(config.read_local_api_token())
        self.assertNotIn("example-secret", repr(cfg))
        info = TurnFacts(chat_kind="p2p", sender_open_id="ou_owner", mode="agent", workspace=self.allowed)
        self.assertNotIn("example-secret", turn_context(info, cfg))

    def test_group_and_workspace_restrictions(self):
        self.assertEqual(config.resolve_workspace_target("默认"), self.allowed)
        self.assertIsNone(config.resolve_workspace_target(str(self.allowed.parent)))
        other = self.allowed.parent / "other"
        other.mkdir()
        self.assertIsNone(config.resolve_workspace_target(str(other)))
        self.record.update(allowed_chat_ids=["oc_demo"], extra_workspaces={"docs": str(other)})
        self.write()
        self.assertEqual(config.load_config().allowed_chat_ids, ["oc_demo"])
        self.assertEqual(config.resolve_workspace_target("docs"), other)
        self.assertEqual(config.resolve_workspace_target(str(other)), other)
        self.assertFalse(config.allowed_workspace_location(self.root / "data"))
        self.assertFalse(config.allowed_workspace_location(self.root.parent))

    def test_malformed_allowlist(self):
        for field, value in (("owner_open_ids", []), ("allowed_chat_ids", ["*"]),
                             ("workspace_mcp", "true"), ("allow_svn_commit", "false"), ("local_api_host", "example.test"),
                             ("enabled_backends", ["cursor"])):
            with self.subTest(field=field):
                self.record[field] = value
                self.write()
                with self.assertRaises(RuntimeError):
                    config.load_config()
                self.record.pop(field)
                self.record["owner_open_ids"] = ["ou_owner"]

    def test_user_grant_revoke_and_invalid_data(self):
        path = self.root / "users.json"
        roster = Permissions(["ou_owner"], path)
        self.assertFalse(roster.ensure_direct_member("ou_friend"))
        self.assertFalse(roster.can("ou_friend", "use"))
        self.assertFalse(path.exists())
        roster.register_by("ou_owner", "ou_friend", "成员")
        self.assertTrue(roster.can("ou_friend", "use"))
        self.assertFalse(roster.can("ou_friend", "edit_other_files"))
        self.assertFalse(roster.can("ou_friend", "lark_read"))
        roster.remove_user("ou_friend")
        self.assertFalse(roster.can("ou_friend", "use"))
        roster.set_user("ou_friend", role="成员")
        path.write_text("{")
        self.assertFalse(roster.can("ou_friend", "use"))
        self.assertTrue(roster.can("ou_owner", "use"))

    def test_collaboration_requires_independent_credentials(self):
        secret = dict(local_api_token="a" * 32)
        self.secret.write_text(json.dumps(secret))
        self.assertTrue(config.read_local_api_token())
        self.assertFalse(config.read_local_api_token(editable=True))
        self.assertFalse(config.read_local_api_token(local=False))
        secret["local_api_edit_token"] = "b" * 32
        self.secret.write_text(json.dumps(secret))
        self.assertEqual(config.read_local_api_token(editable=True), "b" * 32)

    def test_unrelated_process_ignored(self):
        self.assertFalse(is_carried_mcp(ProcInfo(100, 1, "node", "node example-mcp")))

    def test_archive_and_resume(self):
        directory = self.root / "data"
        store = SessionStore(directory)
        try:
            store.upsert("chat", agent_id="codex:first")
            store.append_turn("chat", "user", "hello")
            store.remove("chat", expected_seq=1)
            self.assertEqual(store.history_detail("chat", 1)["turns"][0]["text"], "hello")
            self.assertEqual(store.upsert("chat")["seq"], 2)
        finally:
            store.close()

    def test_prepare_and_check_preserve_local_data(self):
        source = Path(__file__).resolve().parents[1]
        dest = self.allowed / "setup test"
        dest.mkdir()
        for folder in ("bridge", "tools", "defaults"):
            shutil.copytree(source / folder, dest / folder, ignore=shutil.ignore_patterns("__pycache__"))
        for f in ("config.example.json", "secrets.example.json", "requirements.txt", "app.py"):
            shutil.copy(source / f, dest / f)
        def invoke(*args):
            proc = subprocess.run([sys.executable, "-X", "utf8", "tools/setup_bridge.py", *args], cwd=dest,
                                  capture_output=True, encoding="utf-8", timeout=40)
            self.assertNotIn("example-secret", proc.stdout + proc.stderr)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)
        needs = invoke("prepare", "--backend", "codex")["needs"]
        self.assertIn("app_secret", needs)
        self.assertIn("workspace/extra_workspaces", needs)
        path = dest / "config.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf.update(workspace=str(self.root.parent / "allowed-project"), owner_open_ids=["ou_owner"], codex_bin=sys.executable)
        Path(conf["workspace"]).mkdir()
        path.write_text(json.dumps(conf), encoding="utf-8")
        secrets = dest / "secrets.json"
        shutil.copy(self.secret, secrets)
        before = path.read_bytes(), secrets.read_bytes()
        self.assertTrue(invoke("prepare")["ready"])
        self.assertTrue(invoke("check")["offline"])
        self.assertEqual(before, (path.read_bytes(), secrets.read_bytes()))
