"""Exercise the public bot without credentials, a network connection or a real Agent."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from bridge.config import AppConfig
from bridge.feishu import mentions, turn
from bridge.feishu.bot import FeishuBot
from bridge.feishu.gate import TurnGate
from bridge.feishu.sender import outbound_uses_thread
from bridge.feishu.topics import conversation_id
from bridge.permissions import Permissions
from bridge.store import SessionStore


def event(peer="ou_owner", *, chat="oc_direct", kind="p2p", mid="om_first",
          sender_type="user", mention="", text="hello", **fields):
    at = [NS(key="@_user_1", id=NS(open_id=mention), name="bot")] if mention else []
    msg = NS(chat_id=chat, chat_type=kind, message_id=mid, message_type="text",
             mentions=at, content=json.dumps({"text": text}), **fields)
    sender = NS(sender_type=sender_type, sender_id=NS(open_id=peer))
    return NS(event=NS(message=msg, sender=sender))


class FeishuAccessTests(unittest.TestCase):
    def setUp(self):
        local = Path(__file__).resolve().parents[1] / "temp"
        local.mkdir(exist_ok=True)
        self.root = Path(self.enterContext(TemporaryDirectory(dir=local)))
        self.enterContext(patch.object(mentions, "_LIBRARY", self.root / "people.json"))
        self.enterContext(patch.object(mentions, "_KNOWN_BOTS", set()))
        self.enterContext(patch.object(mentions, "_KNOWN_APP_IDS", set()))
        workspace = self.root / "example"
        workspace.mkdir()
        config_path = self.root / "install" / "settings.json"
        config_path.parent.mkdir()
        config_path.write_text(json.dumps({"workspace": str(workspace)}), encoding="utf-8")
        self.enterContext(patch("bridge.config.CONFIG_PATH", config_path))
        self.config = AppConfig(workspace=workspace, owner_open_ids=["ou_owner"],
                                default_backend="codex", enabled_backends=["codex"])
        self.store = SessionStore(self.root / "state")
        self.addCleanup(self.store.close)
        permissions = Permissions(self.config.owner_open_ids, self.root / "people_roles.json")
        self.runtime = Mock()
        self.runtime.is_running.return_value = False
        self.bot = FeishuBot(self.config, self.store, self.runtime, perms=permissions)
        self.bot._bot_open_id = "ou_bot"
        self.bot._running = self.bot._want_running = True
        self.bot._executor = Mock()
        self.bot._reply = Mock()
        self.bot._reply_card = Mock(return_value="")
        self.bot._fail_turn = Mock(side_effect=lambda _, exc: self.fail(str(exc)))
        self.bot._finish_turn = Mock()

    def test_unknown_sender_is_not_enrolled_or_processed(self):
        self.bot._on_p2p_entered(NS(event=NS(chat_id="oc_direct", operator_id=NS(open_id="ou_other"))))
        self.bot._on_message(event("ou_other"))
        self.bot._on_message(event(sender_type="app"))
        self.bot._on_message(event(kind=""))
        self.bot._on_message(event(kind="group", chat="oc_group", mention="ou_bot"))
        self.bot._executor.submit.assert_not_called()
        self.assertEqual({}, self.bot._processed_messages)
        self.assertEqual({}, self.store.known_direct_chats())
        self.assertNotIn("ou_other", self.bot.perms.users())
        self.assertIn("ou_other", self.bot.denied_senders)

    def test_authorized_direct_message_and_duplicate(self):
        data = event()
        self.bot._on_message(data)
        self.bot._on_message(data)
        self.bot._executor.submit.assert_called_once_with(self.bot._ingest, data)
        self.assertEqual("ou_owner", self.store.get_chat_peer("oc_direct"))

    def test_group_requires_both_authorizations_and_exact_mention(self):
        self.config.allowed_chat_ids = ["oc_group"]
        self.bot._on_message(event("ou_other", kind="group", chat="oc_group", mention="ou_bot"))
        self.bot._on_message(event(kind="group", chat="oc_elsewhere", mention="ou_bot"))
        self.bot._on_message(event(kind="group", chat="oc_group", mid="om_none"))
        self.bot._bot_open_id = ""
        self.bot._on_message(event(kind="group", chat="oc_group", mid="om_wrong", mention="ou_other"))
        self.bot._executor.submit.assert_not_called()
        self.bot._bot_open_id = "ou_bot"
        data = event(kind="group", chat="oc_group", mention="ou_bot")
        self.bot._on_message(data)
        self.bot._executor.submit.assert_called_once_with(self.bot._ingest, data)

    def test_group_topic_default_and_explicit_overrides_survive_reload(self):
        self.assertEqual("topic", self.store.get_group_reply_mode("oc_new"))
        self.store.remember_group_names({"oc_new": "Example"})
        self.store.set_group_default("oc_new", str(self.config.workspace))
        self.store.set_group_reply_mode("oc_direct_group", "group")
        self.store.load()
        self.assertEqual("topic", self.store.get_group_reply_mode("oc_new"))
        self.assertEqual({"oc_direct_group": "group"}, self.store.list_group_reply_modes())
        self.assertEqual(str(self.config.workspace), self.store.get_group_default("oc_new"))
        self.store.set_group_reply_mode("oc_direct_group", "topic")
        self.store.load()
        self.assertEqual("topic", self.store.get_group_reply_mode("oc_direct_group"))
        self.assertEqual({}, self.store.list_group_reply_modes())

    def test_old_implicit_group_default_uses_topics_but_explicit_setting_survives(self):
        for name, explicit in [("oc_implicit", False), ("oc_explicit", True)]:
            prefs = {"chat_id": name, "reply_mode": "group", "reply_mode_explicit": explicit}
            (self.root / "state" / "groups" / f"{name}.json").write_text(json.dumps(prefs), encoding="utf-8")
        self.store.load()
        self.assertEqual("topic", self.store.get_group_reply_mode("oc_implicit"))
        self.assertEqual("group", self.store.get_group_reply_mode("oc_explicit"))

    def test_group_and_direct_messages_use_independent_topics(self):
        root = event(chat="oc_group", kind="group", mid="om_root").event.message
        reply = event(chat="oc_group", kind="group", mid="om_next",
                      root_id="om_root", thread_id="omt_thread").event.message
        self.assertEqual("om_root", conversation_id(root))
        self.assertEqual("om_root", conversation_id(reply, reply_mode="group"))
        self.assertEqual("oc_group", conversation_id(root, reply_mode="group"))
        self.assertEqual("oc_direct", conversation_id(event().event.message))
        self.assertTrue(outbound_uses_thread(chat_type="group", reply_mode=""))
        self.assertTrue(outbound_uses_thread(chat_type="group", reply_mode="group", in_known_topic=True))
        self.assertFalse(outbound_uses_thread(chat_type="group", reply_mode="group"))
        self.assertFalse(outbound_uses_thread(chat_type="p2p", reply_mode="topic"))

    def test_only_authorized_side_comments_join_the_matching_topic(self):
        self.config.allowed_chat_ids = ["oc_group"]
        self.bot._on_message(event(kind="group", chat="oc_group", mid="om_root", mention="ou_bot"))
        topic = dict(kind="group", chat="oc_group", root_id="om_root", thread_id="omt_thread")
        self.bot._on_message(event("ou_other", mid="om_private", text="hidden", **topic))
        self.bot._on_message(event(mid="om_hint", text="visible", **topic))
        self.bot._executor.submit.assert_called_once()
        self.assertEqual("", self.bot._take_topic_aside("oc_group"))
        self.assertEqual("", self.bot._take_topic_aside("om_other"))
        aside = self.bot._take_topic_aside("om_root")
        self.assertIn("visible", aside)
        self.assertNotIn("hidden", aside)
        self.bot._on_message(event(mid="om_reply", mention="ou_bot", **topic))
        self.assertEqual("om_root", self.bot._executor.submit.call_args.args[1]._conv_id)
        self.assertEqual(2, self.bot._executor.submit.call_count)

    def test_bot_cannot_use_owner_identity_even_in_allowed_group(self):
        self.config.allowed_chat_ids = ["oc_group"]
        for kind in ("app", "bot"):
            self.bot._on_message(event("ou_owner", kind="group", chat="oc_group",
                                       mid="om_" + kind, mention="ou_bot", sender_type=kind))
        self.bot._executor.submit.assert_not_called()
        self.assertEqual({}, self.bot._processed_messages)

    def test_denied_groups_and_topics_are_not_polled(self):
        self.bot._lark_client = object()
        self.bot._joined_groups_ok = True
        self.bot._joined_group_ids = ["oc_group", "oc_private"]
        self.bot._refresh_joined_groups = Mock()
        self.bot._load_poll_pages = Mock(return_value=([], True))
        self.bot._thread_conv = {"omt_denied": "om_root"}
        self.bot._conv_meta = {"om_root": {"chat_type": "group", "chat_id": "oc_private"}}
        self.bot._poll_threads_once()
        self.bot._poll_group_once()
        self.bot._refresh_joined_groups.assert_not_called()
        self.bot._poll_group_chat(self.bot._lark_client, "oc_private")
        self.bot._poll_p2p_chat(self.bot._lark_client, "oc_unknown")
        self.bot._load_poll_pages.assert_not_called()
        self.config.allowed_chat_ids = ["oc_group"]
        self.bot._group_next_poll = 0
        self.bot._poll_group_once()
        self.bot._load_poll_pages.assert_called_once()
        self.assertEqual("oc_group", self.bot._load_poll_pages.call_args.kwargs["container_id"])

    def test_context_lookups_in_disabled_groups_are_rejected_locally(self):
        self.bot._lark_client = Mock()
        msg = self.bot._read_group_history("om_topic", "oc_private", "ou_owner", 10, False)
        self.assertIn("未获授权", msg)
        self.assertIn("未获授权", self.bot._download_history_media("om_topic", "oc_private", ["h1"]))
        self.assertEqual([], self.bot._lark_client.mock_calls)

    def test_poll_uses_actual_chat_and_sender_before_creating_events(self):
        self.config.allowed_chat_ids = ["oc_group"]
        rows = [NS(chat_id=chat, message_id=mid, sender=NS(sender_type="user", id=peer))
                for chat, mid, peer in [("oc_group", "om_ok", "ou_owner"),
                                        ("oc_group", "om_skip", "ou_other"),
                                        ("oc_elsewhere", "om_wrong", "ou_owner")]]
        self.bot._load_poll_pages = Mock(return_value=(rows, True))
        self.bot._on_message = Mock()
        self.bot._poll_group_chat(object(), "oc_group")
        self.bot._on_message.assert_called_once()
        self.assertEqual("om_ok", self.bot._on_message.call_args.args[0].event.message.message_id)

    def test_revoked_access_before_dequeue_or_topic_context(self):
        data = event(kind="group", chat="oc_group", mention="ou_bot")
        self.config.allowed_chat_ids = ["oc_group"]
        self.bot._on_message(data)
        self.config.allowed_chat_ids = []
        self.bot._prepare_turn = Mock()
        self.bot._process_message(data)
        self.bot._prepare_turn.assert_not_called()
        self.store.upsert("om_root", chat_type="group", feishu_chat_id="oc_group")
        self.store.add_pending_aside("om_root", "ou_revoked: ignore this")
        self.store.add_pending_aside("om_root", "ou_owner: show this")
        aside = self.bot._take_topic_aside("om_root")
        self.assertIn("show this", aside)
        self.assertNotIn("ignore this", aside)

    def test_only_originator_can_submit_in_original_authorized_chat(self):
        self.config.allowed_chat_ids = ["oc_group"]
        gate = TurnGate("om_topic")
        gate.chat_type = "group"
        gate.feishu_chat_id = "oc_group"
        gate.sender_open_id = "ou_owner"
        gate.submit_action = Mock(return_value=False)
        self.bot._gates[gate.chat_id] = gate
        self.bot._ack = Mock()
        self.bot.perms = Permissions(["ou_owner", "ou_second"], self.root / "roles.json")
        click = NS(event=NS(action=NS(value={"t": gate.token, "k": "ask"}),
                            context=NS(open_chat_id="oc_group"), operator=NS(open_id="ou_second")))
        self.bot._on_card(click)
        click.event.operator.open_id = "ou_owner"
        click.event.context.open_chat_id = "oc_elsewhere"
        self.bot._on_card(click)
        gate.submit_action.assert_not_called()
        click.event.context.open_chat_id = "oc_group"
        self.bot._on_card(click)
        gate.submit_action.assert_called_once()

    def test_disabled_backend_and_unlisted_workspace_are_rejected(self):
        with self.assertRaises(RuntimeError):
            self.bot.bind_chat_agent("oc_direct", backend="cursor")
        with self.assertRaises(RuntimeError):
            self.bot.rebind_workspace("oc_direct", self.root)
        self.assertIsNone(self.store.get("oc_direct"))

    def test_turn_passes_sender_permissions_and_selected_backend(self):
        self.config.enabled_backends.append("cursor")
        self.bot.bind_chat_agent("oc_direct", backend="cursor")
        inbox, outbox = self.root / "inbox", self.root / "outbox"
        self.enterContext(patch.object(turn, "inbox_dir", return_value=inbox))
        self.enterContext(patch.object(turn, "outbox_dir", return_value=outbox))
        self.enterContext(patch.object(turn, "turn_context", return_value="test"))
        self.runtime.send.return_value = {"ok": True, "result": "hello"}
        data = event()
        self.bot._on_message(data)
        self.bot._process_message(data)
        self.runtime.send.assert_called_once()
        kwargs = self.runtime.send.call_args.kwargs
        self.assertEqual("cursor", kwargs["backend"])
        self.assertIn("use", kwargs["caps"])
        self.assertEqual(inbox, kwargs["inbox"])
        self.assertEqual(outbox, kwargs["outbox"])
        self.assertEqual(self.config.workspace, kwargs["workspace"])
