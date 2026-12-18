"""Offline coverage for the Feishu message and document boundaries."""
import json
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from bridge.feishu.intake import IntakeMixin
from bridge.feishu.media import attachments, cloud, history, parse, quotes


def message(mid, text, *, peer="owner", chat="current", kind="text", **fields):
    return NS(message_id=mid, chat_id=chat, msg_type=kind, sender=NS(sender_type="user", id=peer),
              body=NS(content=json.dumps({"text": text})), **fields)


def response(*rows):
    return NS(success=lambda: True, data=NS(items=list(rows), has_more=False))


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.client = NS(im=NS(v1=NS(message=self.api)))
        self.bot = IntakeMixin()
        self.bot.perms = NS(can=lambda peer, cap: peer == "owner" and cap == "use")
        self.allowed = self.bot._context_filter("current")
        self.allowed_row = message("om_ok", "visible")
        self.denied_row = message("om_skip", "hidden", peer="visitor", parent_id="om_other")
        self.other_chat = message("om_elsewhere", "other room", chat="other")
        self.enterContext(patch("bridge.feishu.mentions.remember_mentions"))

    def test_quotes_filter_before_traversal_and_record_denied_ids(self):
        self.api.get.side_effect = [response(row) for row in (self.allowed_row, self.denied_row, self.other_chat)]
        rejected = set()
        turns, links = quotes.fetch_message_page(
            self.client, ["om_ok", "om_skip", "om_elsewhere"], allow_message=self.allowed, rejected_ids=rejected
        )
        self.assertEqual(["visible"], [turn.text for turn in turns])
        self.assertEqual({"om_ok": []}, links)
        self.assertEqual({"om_skip", "om_elsewhere"}, rejected)

    def test_thread_and_resume_filter_before_parsing(self):
        event = NS(event=NS(message=NS(message_id="om_now", parent_id="om_skip", thread_id="omt_topic")))
        self.api.get.return_value = response(self.denied_row)
        self.api.list.return_value = response(self.allowed_row, self.denied_row, self.other_chat)
        turns, _, _ = quotes.fetch_quoted_context(self.client, event, allow_message=self.allowed)
        self.assertEqual(["visible"], [turn.text for turn in turns])
        cursor = {"threads": [{"id": "omt_topic"}], "ids": ["om_skip"]}
        turns, _ = quotes.continue_quote_chain(self.client, cursor, allow_message=self.allowed)
        self.assertEqual(["visible"], [turn.text for turn in turns])
        self.assertEqual(2, self.api.get.call_count)

    def test_history_does_not_follow_threads_or_save_refs_from_other_senders(self):
        self.denied_row.thread_id = "omt_private"
        self.denied_row.body.content = json.dumps({"text": "hidden" * 100})
        self.api.list.return_value = response(self.allowed_row, self.other_chat, self.denied_row)
        text, refs, _, shown = history.fetch_chat_history(self.client, "current", allow_message=self.allowed)
        self.assertIn("visible", text)
        self.assertNotIn("hidden", text)
        self.assertNotIn("other room", text)
        self.assertEqual({}, refs)
        self.assertEqual(["om_ok"], shown)
        self.api.list.assert_called_once()

    def test_post_uses_verified_reference_instead_of_snapshot(self):
        quote = {"tag": "quote", "message_id": "om_skip", "content": [
            [{"tag": "text", "text": "hidden"}, {"tag": "image", "image_key": "hidden"}]
        ]}
        post = {"content": [[{"tag": "text", "text": "visible"}, quote]]}
        event = NS(event=NS(message=NS(message_type="post", message_id="om_now", content=json.dumps(post))))
        parsed = parse.parse_message(event)
        self.assertIn("visible", parsed.text)
        self.assertNotIn("hidden", parsed.text)
        self.assertEqual([("quote_ref", "om_skip")], [(item.kind, item.key) for item in parsed.attachments])
        self.assertEqual(["om_skip"], quotes.quote_seed_ids(event, "om_now"))

    def test_denied_card_fallback_does_not_copy_body(self):
        card = NS(message_id="om_skip", message_type="interactive", content="{}")
        self.api.get.return_value = response(self.denied_row)
        quotes.fill_interactive_content(self.client, card, allow_message=self.allowed)
        self.assertEqual("{}", card.content)
        self.api.get.assert_called_once()

    def test_history_cursor_survives_filtered_page(self):
        first = response(self.denied_row)
        first.data.has_more = True
        first.data.page_token = "next"
        self.api.list.side_effect = [first, response(self.allowed_row)]
        text, _, cursor, shown = history.fetch_chat_history(self.client, "current", limit=1,
                                                            allow_message=self.allowed)
        self.assertIn("continue=true", text)
        self.assertEqual([], shown)
        self.assertEqual({"chat_token": "next"}, cursor)
        text, _, cursor, shown = history.fetch_chat_history(self.client, "current", limit=1, cursor=cursor,
                                                            allow_message=self.allowed)
        self.assertIn("visible", text)
        self.assertEqual(["om_ok"], shown)
        self.assertEqual({}, cursor)

    def test_attachments_are_rechecked_when_reopened_or_retried(self):
        self.api.get.return_value = response(self.denied_row)
        self.enterContext(patch.object(history, "history_temp_dir", return_value=Path(".")))
        self.enterContext(patch.object(attachments, "inbox_dir", return_value=Path(".")))
        download = self.enterContext(patch.object(history, "download_resource"))
        retry = self.enterContext(patch.object(attachments, "download_resource"))
        catalog = {"h1": {"kind": "file", "message_id": "om_skip", "key": "file"}}
        result = history.download_history_media(self.client, "current", catalog, ["h1"], allow_message=self.allowed)
        self.assertIn("无法确认来源消息", result)
        item = parse.Attachment(kind="file", source_message_id="om_skip", key="file")
        parsed = parse.ParsedMessage(text="", attachments=[item])
        attachments.materialize_attachments(self.client, chat_id="current", message_id="om_now", parsed=parsed,
                                            allow_message=self.allowed)
        self.assertTrue(item.error)
        download.assert_not_called()
        retry.assert_not_called()

    def test_merge_requires_authorized_outer_message(self):
        host = message("om_merge", "forward", kind="merge_forward")
        child = message("om_child", "forwarded", peer="visitor", upper_message_id="om_merge")
        self.api.get.return_value = response(host, child)
        text, _, _ = history.read_history_message(self.client, "om_merge", kind="merge", allow_message=self.allowed)
        self.assertIn("forwarded", text)
        host.sender.id = "visitor"
        with self.assertRaises(ValueError):
            history.read_history_message(self.client, "om_merge", kind="merge", allow_message=self.allowed)

    def test_document_denial_stops_after_application_request(self):
        args = {"url": "https://example.feishu.cn/sheets/demo"}
        with patch.object(cloud, "_get_json", side_effect=cloud.DocumentAccessDenied("denied")) as call:
            with self.assertRaises(cloud.DocumentAccessDenied):
                cloud.read_feishu_document(self.client, args, Path("."), lambda: None)
        call.assert_called_once()

    def test_wiki_resolution_and_sheet_read(self):
        responses = [
            {"node": {"obj_type": "sheet", "obj_token": "demo"}},
            {"sheets": [{"sheetId": "tab", "rowCount": 1, "columnCount": 1}]},
            {"valueRange": {"range": "tab!A1:A1", "values": [["example"]]}},
        ]
        args = {"url": "https://example.feishu.cn/wiki/demo", "operation": "read", "range": "A1"}
        with patch.object(cloud, "_get_json", side_effect=responses):
            result = cloud.read_feishu_document(self.client, args, Path("."), lambda: None)
        self.assertEqual([["example"]], json.loads(result)["values"])
