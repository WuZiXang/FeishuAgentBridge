import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from bridge.cursor import runtime as cursor_runtime
from bridge.config import AppConfig
from bridge.cursor.runtime import CursorRuntime
from bridge.feishu.bot import FeishuBot
from bridge.feishu.topics import TOPIC_RETIRE_MS, topic_poll_interval
from bridge.feishu.media.attachments import cleanup_old_files
from bridge.feishu.cards import format_elapsed, has_markdown_table, split_text, status_card
from bridge.store import SessionStore

FENCE = "`" * 3


class _Runtime:
    started = False

    def __init__(self, running: set[str] | None = None) -> None:
        self.running = running or set()

    def is_running(self, chat_id: str) -> bool:
        return chat_id in self.running


def _bot(tmp_path: Path, runtime=None) -> FeishuBot:
    config = AppConfig(
        workspace=tmp_path,
        enabled_backends=["cursor"],
        owner_open_ids=["ou_owner", "ou_user", "ou_a", "ou_me", "ou_peer"],
        allowed_chat_ids=["oc_1", "oc_a", "oc_b", "oc_group", "oc_new", "oc_old"],
    )
    return FeishuBot(config, SessionStore(tmp_path), runtime or _Runtime())


class _ListResponse:
    def __init__(self, items):
        self.data = SimpleNamespace(items=items)
        self.code = 0
        self.msg = ""

    def success(self) -> bool:
        return True


def test_split_keeps_code_fences_balanced_and_within_limit():
    code = "\n".join(f"line {index}" for index in range(80))
    text = "开头一段说明。\n\n" + f"{FENCE}python\n{code}\n{FENCE}\n\n结尾一段。"
    chunks = split_text(text, limit=200)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 200
        fences = [line for line in chunk.splitlines() if line.strip().startswith(FENCE)]
        assert len(fences) % 2 == 0
    assert chunks[1].startswith(f"{FENCE}python\n")
    joined = "\n".join(chunks)
    for index in range(80):
        assert f"line {index}" in joined


def test_split_repeats_table_header_in_each_part():
    rows = "\n".join(f"| {index} | 名称{index} |" for index in range(120))
    text = "| 编号 | 名称 |\n|---|---|\n" + rows
    chunks = split_text(text, limit=400)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 400
        assert chunk.startswith("| 编号 | 名称 |\n|---|---|\n")
        assert has_markdown_table(chunk)
    joined = "\n".join(chunks)
    for index in range(120):
        assert f"| {index} | 名称{index} |" in joined


def test_split_prefers_paragraph_breaks():
    first = "甲" * 120
    second = "乙" * 120
    chunks = split_text(first + "\n\n" + second, limit=200)
    assert chunks == [first, second]


def test_table_detection_and_elapsed_text():
    assert has_markdown_table("| a | b |\n|---|---|\n| 1 | 2 |")
    assert has_markdown_table("a | b\n:--- | ---:\n1 | 2")
    assert not has_markdown_table("普通一行 | 带竖线\n下一行")
    assert format_elapsed(45) == "45 秒"
    assert format_elapsed(192) == "3 分 12 秒"
    assert format_elapsed(3720) == "1 小时 2 分"


def test_status_card_is_v2_without_stop_button():
    running = status_card("正在读取", "conv1", running=True)
    assert running["schema"] == "2.0"
    assert running["body"]["elements"] == [{"tag": "markdown", "content": "正在读取"}]
    done = status_card("完成", "conv1", running=False)
    assert [item["tag"] for item in done["body"]["elements"]] == ["markdown"]
    def open_buttons(card):
        return [
            item
            for item in card["body"]["elements"]
            if item.get("behaviors", [{}])[0].get("type") == "open_url"
        ]

    bare_build = status_card("构建 12 http://example.test/demo/12/", "conv1", running=True)
    assert open_buttons(bare_build) == []
    bare_video = status_card("录像 https://video.example/a/clip.mp4", "conv1", running=False)
    assert open_buttons(bare_video) == []
    plain = status_card("说明 https://example.com/readme", "conv1", running=False)
    assert open_buttons(plain) == []
    titled = status_card("见 [说明](https://example.com/readme)", "conv1", running=False)
    assert open_buttons(titled) == []
    named = status_card("看这里 [打开录像](https://video.example/a/clip)", "conv1", running=False)
    assert open_buttons(named) == []
    assert "[打开录像](" in named["body"]["elements"][0]["content"]
    running_links = status_card(
        "[打开构建](http://example.test/demo/12/) [打开录像](https://video.example/a/clip.mp4)",
        "conv1",
        running=True,
    )
    assert open_buttons(running_links) == []
    assert "[打开构建](" in running_links["body"]["elements"][0]["content"]
    assert [item["tag"] for item in running_links["body"]["elements"]] == ["markdown"]
    done_links = status_card(
        "[打开构建](http://example.test/demo/12/) [打开录像](https://video.example/a/clip.mp4)",
        "conv1",
        running=False,
    )
    assert open_buttons(done_links) == []
    assert "[打开构建](" in done_links["body"]["elements"][0]["content"]
    assert "[打开录像](" in done_links["body"]["elements"][0]["content"]


def test_deliver_text_buttons_only_action_links(tmp_path: Path):
    bot = _bot(tmp_path)
    sent: list[tuple[str, str]] = []
    bot._send_open_api = lambda _data, msg_type, content, quote_user=False: sent.append((msg_type, content)) or ""
    text = "[打开录像](https://video.example/a/clip.mp4) [打开构建](http://example.test/demo/12/)"
    assert bot._deliver_text(_data("group"), text, mention_open_ids=["ou_asker"])
    assert sent[0][0] == "interactive"
    card = json.loads(sent[0][1])
    labels = [
        item["text"]["content"]
        for item in card["body"]["elements"]
        if item.get("behaviors", [{}])[0].get("type") == "open_url"
    ]
    assert labels == []
    body = card["body"]["elements"][0]["content"]
    assert "[打开录像](" in body
    assert "[打开构建](" in body
    assert body.startswith("<at id=ou_asker></at>\n")

    sent.clear()
    for plain in (
        "说明 https://example.com/readme",
        "见 [说明](https://example.com/readme)",
        "见 [文档](https://example.com/doc)",
        "见 [https://example.com/readme](https://example.com/readme)",
    ):
        assert bot._deliver_text(_data("group"), plain)
        assert sent[-1][0] == "post"
        assert "open_url" not in sent[-1][1]


def test_poll_interval_slows_down_but_never_stops():
    assert topic_poll_interval(60 * 1000) == 10.0
    assert topic_poll_interval(2 * 3600 * 1000 - 1) == 10.0
    assert topic_poll_interval(2 * 3600 * 1000) == 15.0
    assert topic_poll_interval(10 * 3600 * 1000) == 15.0
    assert topic_poll_interval(TOPIC_RETIRE_MS * 10) == 15.0


def _poll_bot(tmp_path: Path, *, last_ms: int, runtime=None):
    bot = _bot(tmp_path, runtime)
    calls: list[str] = []

    def fake_list(_request):
        calls.append("list")
        return _ListResponse([])

    bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(list=fake_list))))
    bot._running = True
    bot._remember_thread("om_root", "omt_1", "oc_group", "group", since_ms=last_ms, active_ms=last_ms)
    return bot, calls


def test_topic_without_messages_for_a_day_is_retired(tmp_path: Path):
    old = int(time.time() * 1000) - TOPIC_RETIRE_MS - 60 * 1000
    bot, calls = _poll_bot(tmp_path, last_ms=old)
    bot._active_convs.add("om_root")
    bot._poll_threads_once()
    bot._poll_threads_once()
    assert calls == []
    assert "omt_1" in bot._thread_dormant
    assert bot._thread_conv["omt_1"] == "om_root"
    assert "om_root" in bot._active_convs

    bot._remember_thread("om_root", "omt_1", "oc_group", "group", since_ms=int(time.time() * 1000))
    assert "omt_1" not in bot._thread_dormant
    bot._poll_threads_once()
    assert calls == ["list"]


def test_retired_topic_keeps_routing_after_switch_to_group_mode(tmp_path: Path):
    from bridge.feishu.intake import should_accept_group_message
    from bridge.feishu.topics import conversation_id

    old = int(time.time() * 1000) - TOPIC_RETIRE_MS - 60 * 1000
    bot, _calls = _poll_bot(tmp_path, last_ms=old)
    bot.store.set_group_reply_mode("oc_group", "group")
    bot._poll_threads_once()
    assert "omt_1" in bot._thread_dormant
    message = SimpleNamespace(
        chat_type="group",
        chat_id="oc_group",
        message_id="om_new",
        root_id="om_root",
        thread_id="omt_1",
        content="{}",
        mentions=[],
    )
    assert should_accept_group_message(
        message,
        "ou_bot",
        known_convs=set(bot._active_convs),
        known_threads=set(bot._thread_conv),
        topic_roots=set(bot._topic_roots),
        reply_mode="group",
    ) is True
    assert bot._is_tracked_topic_message(message)
    assert conversation_id(message, bot._thread_conv, reply_mode="group") == "om_root"
    data = SimpleNamespace(event=SimpleNamespace(message=message))
    assert bot._stamp_conversation(data) == "om_root"
    assert "omt_1" not in bot._thread_dormant


def test_retire_and_wake_race_keeps_poll_floor(tmp_path: Path):
    old = int(time.time() * 1000) - TOPIC_RETIRE_MS - 60 * 1000
    bot, _calls = _poll_bot(tmp_path, last_ms=old)
    bot._thread_polled["omt_1"] = old + 5
    assert bot._retire_thread("omt_1", "om_root")
    bot._touch_thread("omt_1", old - 1000)
    assert "omt_1" in bot._thread_dormant
    bot._touch_thread("omt_1", int(time.time() * 1000))
    assert "omt_1" not in bot._thread_dormant
    assert bot._thread_since["omt_1"] == old
    assert bot._thread_polled["omt_1"] == old + 5


def test_table_card_failure_retries_as_post_in_place(tmp_path: Path):
    bot = _bot(tmp_path)
    sent: list[str] = []

    def send(_data, msg_type, _content, quote_user=False):
        if msg_type == "interactive":
            raise RuntimeError("card rejected")
        sent.append(msg_type)
        return "om_x"

    fallback: list[str] = []
    bot._send_open_api = send
    bot._send_chat_post = lambda chat_id, text, mention_open_ids=None: fallback.append(text) or ""
    assert bot._deliver_text(_data(), "| a | b |\n|---|---|\n| 1 | 2 |")
    assert sent == ["post"]
    assert fallback == []


def test_busy_topic_is_not_retired_and_still_polled(tmp_path: Path):
    old = int(time.time() * 1000) - TOPIC_RETIRE_MS - 60 * 1000
    bot, calls = _poll_bot(tmp_path, last_ms=old, runtime=_Runtime({"om_root"}))
    bot._poll_threads_once()
    assert "omt_1" not in bot._thread_dormant
    assert calls == ["list"]


def test_repeated_restarts_still_retire_stale_topics(tmp_path: Path):
    store_path = tmp_path
    store = SessionStore(store_path)
    store.upsert("om_old", chat_type="group", thread_id="omt_old", feishu_chat_id="oc_group")
    store.note_message_at("om_old", int(time.time() * 1000) - 3 * 86400 * 1000)
    for _restart in range(3):
        bot = FeishuBot(AppConfig(allowed_chat_ids=["oc_group"]), SessionStore(store_path), _Runtime())
        bot._lark_client = SimpleNamespace(
            im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(list=lambda _r: _ListResponse([]))))
        )
        bot._running = True
        bot._restore_threads()
        bot._poll_threads_once()
        assert "omt_old" in bot._thread_dormant
        assert bot._thread_conv["omt_old"] == "om_old"


def test_idle_topic_is_polled_less_often(tmp_path: Path):
    two_hours_ago = int(time.time() * 1000) - 3 * 3600 * 1000
    bot, calls = _poll_bot(tmp_path, last_ms=two_hours_ago)
    bot._poll_threads_once()
    bot._poll_threads_once()
    assert calls == ["list"]
    bot._thread_next_poll["omt_1"] = 0.0
    bot._poll_threads_once()
    assert calls == ["list", "list"]


def test_restart_puts_stale_topics_to_sleep(tmp_path: Path, monkeypatch):
    bot = _bot(tmp_path)
    stale = time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime(time.time() - 3 * 86400))
    with monkeypatch.context() as patch:
        patch.setattr("bridge.store._now_iso", lambda: stale)
        bot.store.upsert("om_old", chat_type="group", thread_id="omt_old", feishu_chat_id="oc_group")
    bot.store.upsert("om_new", chat_type="group", thread_id="omt_new", feishu_chat_id="oc_group")
    bot._lark_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(list=lambda _r: _ListResponse([]))))
    )
    bot._running = True
    bot._restore_threads()
    bot._poll_threads_once()
    assert "omt_new" not in bot._thread_dormant
    assert "omt_old" in bot._thread_dormant
    assert "om_old" in bot._active_convs
    assert bot.store.last_message_at("om_old") is not None


def test_cleanup_removes_only_old_files(tmp_path: Path):
    root = tmp_path / "inbox"
    chat = root / "abc"
    chat.mkdir(parents=True)
    old_file = chat / "old.jpg"
    new_file = root / "keep" / "new.jpg"
    new_file.parent.mkdir()
    old_file.write_bytes(b"x")
    new_file.write_bytes(b"y")
    eight_days = time.time() - 8 * 86400
    os.utime(old_file, (eight_days, eight_days))
    os.utime(chat, (eight_days, eight_days))
    fresh_empty = root / "downloading"
    fresh_empty.mkdir()
    assert cleanup_old_files(root) == 1
    assert not old_file.exists()
    assert not chat.exists()
    assert new_file.exists()
    assert fresh_empty.is_dir()
    assert root.is_dir()


def test_watchdog_stops_a_run_without_progress(monkeypatch):
    monkeypatch.setattr(cursor_runtime, "WATCHDOG_TICK_SEC", 0.01)
    monkeypatch.setattr(cursor_runtime, "TURN_IDLE_LIMIT_SEC", 0.05)
    runtime = CursorRuntime(AppConfig())
    cancelled = threading.Event()
    run = SimpleNamespace(supports=lambda _name: True, cancel=cancelled.set)
    activity = {"at": time.monotonic(), "timed_out": ""}
    stop = threading.Event()
    thread = threading.Thread(target=runtime._watch_run, args=(run, "c1", activity, stop), daemon=True)
    thread.start()
    assert cancelled.wait(2)
    thread.join(2)
    assert "没有任何进展" in activity["timed_out"]


def test_watchdog_quits_when_run_finishes(monkeypatch):
    monkeypatch.setattr(cursor_runtime, "WATCHDOG_TICK_SEC", 0.01)
    runtime = CursorRuntime(AppConfig())
    run = SimpleNamespace(supports=lambda _name: True, cancel=lambda: None)
    stop = threading.Event()
    stop.set()
    thread = threading.Thread(
        target=runtime._watch_run,
        args=(run, "c1", {"at": time.monotonic(), "timed_out": ""}, stop),
        daemon=True,
    )
    thread.start()
    thread.join(2)
    assert not thread.is_alive()


def _data(chat_type: str = "group"):
    message = SimpleNamespace(
        chat_type=chat_type,
        chat_id="oc_group",
        message_id="om_1",
        root_id="",
        thread_id="",
        content="{}",
        mentions=[],
    )
    return SimpleNamespace(event=SimpleNamespace(message=message))


def test_queued_message_falls_back_to_text_without_reaction(tmp_path: Path):
    bot = _bot(tmp_path, _Runtime({"oc_group"}))
    replies: list[str] = []
    bot._reply = lambda _data, text, quote_user=False: replies.append(text) or ""
    bot._lane_alive.add("oc_group")
    bot._want_running = True
    bot._enqueue("oc_group", _data(), None)
    assert replies and "已记下" in replies[0]


def test_queued_message_uses_reaction_when_possible(tmp_path: Path):
    bot = _bot(tmp_path, _Runtime({"oc_group"}))
    replies: list[str] = []
    bot._reply = lambda _data, text, quote_user=False: replies.append(text) or ""
    bot._react = lambda _data, _emoji: True
    bot._lane_alive.add("oc_group")
    bot._want_running = True
    bot._enqueue("oc_group", _data(), None)
    assert replies == []


def test_new_message_uses_context_reaction(tmp_path: Path, monkeypatch):
    bot = _bot(tmp_path)
    reactions = []
    processed = threading.Event()
    bot._react = lambda _data, emoji: reactions.append(emoji) or True
    bot._lane_loop = lambda _chat_id: processed.set()
    monkeypatch.setattr("bridge.feishu.turn.random.choice", lambda options: options[0])
    for chat_type in ("p2p", "group"):
        data = _data(chat_type)
        data.event.message.message_type = "text"
        data.event.message.content = json.dumps({"text": "谢谢，辛苦啦"})
        processed.clear()
        bot._lane_alive.clear()
        bot._queues.clear()
        bot._enqueue("oc_group", data, None)
        assert processed.wait(1)
    assert reactions == ["THANKS", "THANKS"]


def test_quiet_and_replayed_messages_skip_reactions(tmp_path: Path):
    bot = _bot(tmp_path, _Runtime({"oc_group"}))
    reactions = []
    replies = []
    bot._react = lambda _data, emoji: reactions.append(emoji) or False
    bot._reply = lambda _data, text, **kwargs: replies.append(text) or ""
    bot._lane_alive.add("oc_group")
    bot._enqueue("oc_group", _data(), None, quiet=True)
    bot._enqueue("oc_group", _data(), None, replay=True)
    assert reactions == []
    assert replies == []


def test_reaction_failure_does_not_block_new_message(tmp_path: Path):
    bot = _bot(tmp_path)
    processed = threading.Event()
    replies = []
    bot._react = lambda *_args: False
    bot._reply = lambda _data, text, **kwargs: replies.append(text) or ""
    bot._lane_loop = lambda _chat_id: processed.set()
    bot._enqueue("oc_group", _data(), None)
    assert processed.wait(1)
    assert replies == []


def test_processing_starts_before_waiting_for_reaction(tmp_path: Path):
    bot = _bot(tmp_path)
    processed = threading.Event()
    bot._lane_loop = lambda _chat_id: processed.set()

    def react(_data, _emoji):
        assert processed.wait(1)
        return True

    bot._react = react
    bot._enqueue("oc_group", _data(), None)


def test_message_reactions_match_context_and_allow_variation(monkeypatch):
    from bridge.feishu.turn import message_reaction

    data = _data()
    data.event.message.message_type = "text"
    for text, choices in (
        ("示例报错，谢谢", {"THINKING", "MUSCLE"}),
        ("谢谢，辛苦啦", {"THANKS", "BLUSH", "FINGERHEART"}),
        ("太好了，成功了", {"APPLAUSE", "YEAH", "THUMBSUP"}),
        ("示例运行成功了", {"APPLAUSE", "YEAH", "THUMBSUP"}),
        ("你好", {"WAVE", "SMILE", "BLUSH"}),
        ("头像更卡通一点", {"WITTY", "THINKING", "MUSCLE"}),
        ("帮我处理一下", {"THINKING", "MUSCLE", "OK"}),
    ):
        data.event.message.content = json.dumps({"text": text})
        monkeypatch.setattr("bridge.feishu.turn.random.choice", lambda options: options[0])
        first = message_reaction(data)
        monkeypatch.setattr("bridge.feishu.turn.random.choice", lambda options: options[-1])
        last = message_reaction(data)
        assert first in choices and last in choices and first != last


def test_message_reaction_handles_nontext_and_missing_fields():
    from bridge.feishu.turn import message_reaction

    data = _data()
    data.event.message.message_type = "image"
    data.event.message.content = json.dumps({"image_key": "img_test"})
    assert message_reaction(data) in {"THINKING", "MUSCLE", "OK"}
    assert message_reaction(SimpleNamespace()) in {"THINKING", "MUSCLE", "OK"}


def test_long_wait_result_goes_to_new_message_and_mentions_only_first_part(tmp_path: Path):
    from bridge.feishu.turn import result_goes_to_card, waited_seconds

    assert result_goes_to_card(has_card=True, stopped=False, long_wait=False, length=100)
    assert not result_goes_to_card(has_card=True, stopped=False, long_wait=True, length=100)
    assert not result_goes_to_card(has_card=True, stopped=True, long_wait=False, length=100)
    assert not result_goes_to_card(has_card=True, stopped=False, long_wait=False, length=9000)
    assert not result_goes_to_card(has_card=False, stopped=False, long_wait=False, length=100)

    received = time.monotonic() - 5 * 60
    assert waited_seconds(received, 20.0) >= 299
    assert waited_seconds(None, 20.0) == 20.0

    from bridge.feishu.turn import should_mention

    assert should_mention(long_wait=True, stopped=False, timed_out=False, chat_type="group")
    assert should_mention(long_wait=True, stopped=True, timed_out=True, chat_type="group")
    assert not should_mention(long_wait=True, stopped=True, timed_out=False, chat_type="group")
    assert not should_mention(long_wait=True, stopped=False, timed_out=False, chat_type="p2p")
    assert not should_mention(long_wait=False, stopped=False, timed_out=False, chat_type="group")

    bot = _bot(tmp_path)
    sent: list[tuple[str, str]] = []
    bot._send_open_api = lambda _data, msg_type, content, quote_user=False: sent.append((msg_type, content)) or ""
    assert bot._deliver_text(_data("group"), ("甲" * 3000) + "\n\n" + ("乙" * 3000), mention_open_ids=["ou_asker"])
    first = json.loads(sent[0][1])["zh_cn"]["content"]
    second = json.loads(sent[1][1])["zh_cn"]["content"]
    assert first[0] == [{"tag": "at", "user_id": "ou_asker"}]
    assert first[1][0]["tag"] == "md"
    assert [row[0]["tag"] for row in second] == ["md"]

    fallback: list[str] = []

    def fail(_data, _msg_type, _content, quote_user=False):
        raise RuntimeError("original message recalled")

    bot._send_open_api = fail
    bot._send_chat_post = lambda chat_id, text, mention_open_ids=None: fallback.append(mention_open_ids) or ""
    assert bot._deliver_text(_data("group"), "短结果", mention_open_ids=["ou_asker"])
    assert fallback == [["ou_asker"]]

    bot._send_open_api = lambda _data, msg_type, content, quote_user=False: sent.append((msg_type, content)) or ""
    sent.clear()
    bot._deliver_text(_data("group"), "| a | b |\n|---|---|\n| 1 | 2 |", mention_open_ids=["ou_asker"])
    card = json.loads(sent[0][1])
    assert sent[0][0] == "interactive"
    assert card["body"]["elements"][0]["content"].startswith("<at id=ou_asker></at>\n")
    sent.clear()
    bot._deliver_text(
        _data("group"),
        "| a | b |\n|---|---|\n| 1 | 2 |",
        mention_open_ids=["ou_a", "ou_b"],
    )
    two = json.loads(sent[0][1])
    assert two["body"]["elements"][0]["content"].startswith("<at id=ou_a></at> <at id=ou_b></at>\n")

    attempts: list[list[str]] = []

    def reject_at(_data, msg_type, content, quote_user=False):
        body = json.loads(content)
        if msg_type == "post":
            rows = body["zh_cn"]["content"]
            has_at = rows[0][0].get("tag") == "at"
        else:
            has_at = "<at id=" in body["body"]["elements"][0]["content"]
        attempts.append(["at" if has_at else "plain"])
        if has_at:
            raise RuntimeError("at rejected")
        return "om_plain"

    bot._send_open_api = reject_at
    bot._send_chat_post = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("at rejected"))
    assert bot._deliver_text(_data("group"), "结果", mention_open_ids=["ou_asker"])
    assert attempts == [["at"], ["plain"]]


def test_finish_later_uses_registered_mentions_after_the_form_wait(tmp_path: Path):
    bot = _bot(tmp_path)
    captured: list[list[str]] = []
    bot._mark_status = lambda *_args, **_kwargs: False
    bot._deliver_text = lambda _data, _text, mention_open_ids=None: captured.append(list(mention_open_ids or [])) or True
    bot._emit = lambda *_args, **_kwargs: None
    turn = SimpleNamespace(
        sender_open_id="ou_asker",
        chat_type="group",
        started=time.monotonic() - 120,
        gate=SimpleNamespace(reply_mentions=["ou_extra"], form_answered_at=time.monotonic()),
    )
    data = SimpleNamespace(_received_mono=time.monotonic() - 120)
    bot._finish_later(turn, "先不配", "c1", "", data)
    assert captured == [[]]
    captured.clear()
    turn.gate.form_answered_at = time.monotonic() - 120
    bot._finish_later(turn, "先不配", "c1", "", data)
    assert captured == [["ou_asker", "ou_extra"]]


def test_history_media_can_be_downloaded_after_reading_history(tmp_path: Path, monkeypatch, patch_media):
    from bridge.feishu import turn as feishu_turn

    bot = _bot(tmp_path)
    bot.store.upsert("conv1", chat_type="group", feishu_chat_id="oc_group")
    bot._lark_client = object()
    catalog = {"h1": {"message_id": "om_img", "kind": "image", "key": "img_key", "name": ""}}
    monkeypatch.setattr(
        feishu_turn,
        "fetch_chat_history",
        lambda *_a, **_k: ("1. 同事丁: [图片 h1]", catalog, {}, ["om_img"]),
    )
    downloaded: list[tuple[str, str, str]] = []

    def fake_download(_client, *, message_id, file_key, resource_type, dest):
        downloaded.append((message_id, file_key, resource_type))
        return dest

    patch_media("_message_items", lambda *_a, **_k: [SimpleNamespace(message_id="om_img")])
    patch_media("download_resource", fake_download)
    patch_media("history_temp_dir", lambda _chat_id: tmp_path)

    assert "先调用 read_group_messages" in bot._download_history_media("conv1", "oc_group", ["h1"])
    text = bot._read_group_history("conv1", "oc_group", "ou_me", 50, False)
    assert text == "1. 同事丁: [图片 h1]"
    result = bot._download_history_media("conv1", "oc_group", ["h1"])
    assert "已下载" in result
    assert downloaded == [("om_img", "img_key", "image")]
    assert "先调用 read_group_messages" in bot._download_history_media("conv2", "oc_group", ["h1"])


def test_download_history_tool_is_registered():
    from bridge.cursor.tools import _interaction_tools

    calls: list[object] = []
    tools = _interaction_tools({"download_history_media": lambda ids: calls.append(ids) or "ok"})
    assert "download_history_media" in tools
    assert tools["download_history_media"].execute({"ids": ["h1", "h2"]}, None) == "ok"
    assert calls == [["h1", "h2"]]


def test_running_status_text_keeps_elapsed_time(tmp_path: Path):
    bot = _bot(tmp_path)
    patched: list[str] = []
    bot._patch_post = lambda _mid, text, **_kwargs: patched.append(text)
    bot._status_ids["c1"] = "om_card"
    bot._progress_views["c1"] = {"summary": "正在读取", "started": time.monotonic() - 125}
    bot._mark_status("c1", "已收到提交，正在继续。", running=True)
    assert patched[-1].startswith("已收到提交，正在继续。")
    assert "已用时 2 分" in patched[-1]
    assert bot._progress_views["c1"]["summary"] == "已收到提交，正在继续。"
    bot._mark_status("c1", "这一轮已停止", running=False)
    assert patched[-1] == "这一轮已停止"


def test_split_right_after_the_table_rule_still_carries_the_head():
    head = "| 名称 | 说明 |\n| --- | --- |"
    rows = "\n".join(f"| 第{index}行 | {'内容' * 20} |" for index in range(12))
    # 表头前面的正文正好把第一段填到分隔行为止。
    lead = "前言。" * 60
    text = f"{lead}\n{head}\n{rows}"
    limit = len(lead) + len(head) + 12
    chunks = split_text(text, limit=limit)
    assert len(chunks) > 2
    # 第一段不留一张只有表头的空表；后面每一段都是完整的表。
    assert "| --- |" not in chunks[0]
    for chunk in chunks[1:]:
        assert chunk.startswith(head), chunk[:60]
        assert has_markdown_table(chunk)
    for index in range(12):
        assert sum(f"| 第{index}行 |" in chunk for chunk in chunks) == 1
