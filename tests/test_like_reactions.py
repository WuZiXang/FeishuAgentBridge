import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridge.config import AppConfig
from bridge.feishu.bot import FeishuBot
from bridge.store import SessionStore


def _like_event(**changes):
    from lark_oapi.api.im.v1 import P2ImMessageReactionCreatedV1

    event = {
        "message_id": "om_liked",
        "reaction_type": {"emoji_type": "THUMBSUP"},
        "operator_type": "user",
        "user_id": {"open_id": "ou_person"},
        "action_time": str(int(time.time() * 1000)),
    }
    event.update(changes)
    return P2ImMessageReactionCreatedV1({"event": event})


def _bot(tmp_path: Path):
    bot = FeishuBot(AppConfig(app_id="cli_bot", owner_open_ids=["ou_person", "ou_second"], allowed_chat_ids=["oc_demo"]), SessionStore(tmp_path), SimpleNamespace())
    bot._bot_open_id = "ou_bot"
    bot._want_running = True
    bot._executor = SimpleNamespace(submit=lambda task, *args: task(*args))
    calls = {"read": [], "react": []}
    message = SimpleNamespace(chat_id="oc_demo", message_id="om_liked", sender=SimpleNamespace(id="cli_bot"))

    def get_message(request):
        calls["read"].append(request.message_id)
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[message]))

    def create_reaction(request):
        calls["react"].append((request.message_id, request.request_body.reaction_type.emoji_type))
        return SimpleNamespace(success=lambda: True)

    bot._lark_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(get=get_message),
        message_reaction=SimpleNamespace(create=create_reaction),
    )))
    return bot, calls, message


@pytest.mark.parametrize("emoji", ["THUMBSUP", "DarkThumbsup", "PRAISE"])
def test_user_like_adds_a_happy_reaction_to_the_same_bot_message(tmp_path, emoji):
    bot, calls, _message = _bot(tmp_path)
    bot._on_reaction_created(_like_event(reaction_type={"emoji_type": emoji}))
    assert calls["read"] == ["om_liked"]
    assert len(calls["react"]) == 1
    message_id, emoji = calls["react"][0]
    assert message_id == "om_liked"
    assert emoji in {
        "SMILE", "BLUSH", "JOYFUL", "APPLAUSE", "CLAP",
        "MUSCLE", "STRIVE", "SALUTE", "YEAH", "FISTBUMP",
    }


@pytest.mark.parametrize("chosen", ["APPLAUSE", "CLAP", "MUSCLE", "STRIVE", "SALUTE", "YEAH", "FISTBUMP"])
def test_positive_replies_can_select_each_added_reaction(tmp_path, monkeypatch, chosen):
    bot, calls, _message = _bot(tmp_path)

    def choose(options):
        assert chosen in options
        return chosen

    monkeypatch.setattr("bridge.feishu.intake.random.choice", choose)
    bot._on_reaction_created(_like_event(reaction_type={"emoji_type": "DarkThumbsup"}))
    assert calls["react"] == [("om_liked", chosen)]


@pytest.mark.parametrize("sender", [
    SimpleNamespace(id="ou_someone"),
    SimpleNamespace(id="cli_other_bot"),
    None,
])
def test_likes_on_other_messages_do_not_get_a_self_reaction(tmp_path, sender):
    bot, calls, message = _bot(tmp_path)
    message.sender = sender
    bot._on_reaction_created(_like_event())
    assert calls["react"] == []


def test_bot_identity_in_open_bot_id_is_recognized(tmp_path):
    bot, calls, message = _bot(tmp_path)
    message.sender = SimpleNamespace(id="", open_bot_id="ou_bot")
    bot._on_reaction_created(_like_event())
    assert len(calls["react"]) == 1


@pytest.mark.parametrize("changes", [
    {"operator_type": "app", "app_id": "cli_bot"},
    {"operator_type": "app", "app_id": "cli_other_bot"},
    {"reaction_type": {"emoji_type": "SMILE"}},
    {"reaction_type": {"emoji_type": "THUMBSDOWN"}},
    {"reaction_type": {"emoji_type": "DarkThumbsDown"}},
    {"message_id": ""},
    {"action_time": "invalid"},
])
def test_other_reactions_and_invalid_events_are_ignored(tmp_path, changes):
    bot, calls, _message = _bot(tmp_path)
    bot._on_reaction_created(_like_event(**changes))
    assert calls == {"read": [], "react": []}


def test_repeated_likes_and_self_reactions_do_not_loop(tmp_path):
    bot, calls, _message = _bot(tmp_path)
    bot._on_reaction_created(_like_event())
    bot._on_reaction_created(_like_event())
    bot._on_reaction_created(_like_event(user_id={"open_id": "ou_second"}))
    bot._on_reaction_created(_like_event(reaction_type={"emoji_type": "DarkThumbsup"}))
    bot._on_reaction_created(_like_event(reaction_type={"emoji_type": "PRAISE"}))
    emoji = calls["react"][0][1]
    bot._on_reaction_created(_like_event(operator_type="app", reaction_type={"emoji_type": emoji}))
    assert len(calls["read"]) == len(calls["react"]) == 1


def test_repeated_events_are_deduplicated_while_the_worker_is_pending(tmp_path):
    bot, calls, _message = _bot(tmp_path)
    jobs = []
    bot._executor = SimpleNamespace(submit=lambda task, *args: jobs.append((task, args)))
    bot._on_reaction_created(_like_event())
    bot._on_reaction_created(_like_event())
    assert len(jobs) == 1
    task, args = jobs[0]
    task(*args)
    assert len(calls["react"]) == 1


def test_failed_reaction_can_be_retried_on_a_later_event(tmp_path):
    bot, calls, _message = _bot(tmp_path)
    create = bot._lark_client.im.v1.message_reaction.create
    bot._lark_client.im.v1.message_reaction.create = lambda _request: SimpleNamespace(
        success=lambda: False, code=1, msg="test failure",
    )
    bot._on_reaction_created(_like_event())
    assert "om_liked" not in bot._happy_reactions
    bot._lark_client.im.v1.message_reaction.create = create
    bot._on_reaction_created(_like_event())
    assert len(calls["react"]) == 1


def test_message_read_failure_releases_the_pending_reaction(tmp_path):
    bot, calls, _message = _bot(tmp_path)

    def fail(_request):
        raise TimeoutError("test timeout")

    bot._lark_client.im.v1.message.get = fail
    bot._on_reaction_created(_like_event())
    assert calls["react"] == []
    assert "om_liked" not in bot._happy_reactions


def test_stale_and_stopped_events_are_ignored(tmp_path):
    bot, calls, _message = _bot(tmp_path)
    bot._accept_after_ms = int(time.time() * 1000)
    bot._on_reaction_created(_like_event(action_time=str(bot._accept_after_ms - 60_000)))
    bot._want_running = False
    bot._on_reaction_created(_like_event())
    assert calls == {"read": [], "react": []}


def test_shutdown_during_submit_releases_the_pending_reaction(tmp_path):
    bot, calls, _message = _bot(tmp_path)

    def reject(*_args):
        raise RuntimeError("executor stopped")

    bot._executor = SimpleNamespace(submit=reject)
    bot._on_reaction_created(_like_event())
    assert "om_liked" not in bot._happy_reactions
    assert calls == {"read": [], "react": []}


def test_start_registers_the_like_event_handler(tmp_path, monkeypatch):
    bot, calls, _message = _bot(tmp_path)
    monkeypatch.setattr("bridge.feishu.bot.patch_lark_card_callback", lambda: None)
    monkeypatch.setattr("bridge.feishu.http_pool.install_lark_http_session", lambda: None)
    monkeypatch.setattr(bot, "_ws_loop", lambda _generation: None)
    monkeypatch.setattr(bot, "_load_bot_open_id", lambda: None)
    monkeypatch.setattr(bot, "_restore_threads", lambda: None)
    monkeypatch.setattr(bot, "_start_topic_poll", lambda: None)
    client = bot._lark_client
    bot.start()
    bot._ws_thread.join(timeout=1)
    bot._lark_client = client
    handler = bot._event_handler._processorMap["p2.im.message.reaction.created_v1"]
    handler.do(_like_event())
    assert len(calls["react"]) == 1
