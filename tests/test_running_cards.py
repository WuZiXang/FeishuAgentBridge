import pytest

from bridge.feishu.cards import status_card
from bridge.paths import ROOT
from bridge.system import restart, running_cards
from bridge.system.processes import ProcInfo
from bridge.system.running_cards import (
    DISCONNECT_TEXT,
    apply_terminal,
    arm_close_cards,
    begin_terminal,
    classify_restart_cards,
    close_cards_requested,
    load_running_cards,
    remember_running_card,
    reset_memory,
)


@pytest.fixture(autouse=True)
def isolated_cards(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setattr(running_cards, "state_dir", lambda: tmp_path)
    reset_memory()
    yield
    reset_memory()


def test_finished_card_stays_out_of_the_list():
    remember_running_card("om_done", "oc_chat")
    begin_terminal("om_done")
    apply_terminal("om_done", "sent")
    begin_terminal("om_done")
    apply_terminal("om_done", "skip")
    apply_terminal("om_done", "error")
    assert load_running_cards() == {}
    remember_running_card("om_done", "oc_chat")
    assert load_running_cards() == {}


def test_failed_terminal_update_puts_the_card_back():
    remember_running_card("om_live", "oc_chat")
    begin_terminal("om_live")
    apply_terminal("om_live", "skip")
    assert load_running_cards() == {"om_live": "oc_chat"}


def test_success_after_a_failed_update_still_removes_the_card():
    remember_running_card("om_live", "oc_chat")
    begin_terminal("om_live")
    apply_terminal("om_live", "skip")
    begin_terminal("om_live")
    apply_terminal("om_live", "sent")
    assert load_running_cards() == {}


def test_restart_batch_ignores_a_normal_start_and_a_bad_file():
    remember_running_card("om_live", "oc_chat")
    assert classify_restart_cards() == ("absent", {})

    arm_close_cards()
    kind, cards = classify_restart_cards()
    assert kind == "ready"
    assert cards == {"om_live": "oc_chat"}
    assert close_cards_requested()

    running_cards.cards_path().write_text("{", encoding="utf-8")
    assert classify_restart_cards()[0] == "unreadable"
    assert close_cards_requested()

    running_cards.cards_path().unlink()
    assert classify_restart_cards() == ("empty", {})
    assert close_cards_requested()


def test_empty_list_is_empty_not_unreadable():
    arm_close_cards()
    running_cards.cards_path().write_text("{}", encoding="utf-8")
    assert classify_restart_cards() == ("empty", {})


def test_disconnect_card_has_no_stop_button():
    card = status_card(
        DISCONNECT_TEXT,
        "oc_chat",
        running=False,
        template="grey",
        subtitle="已断开",
    )
    assert card["body"]["elements"] == [{"tag": "markdown", "content": DISCONNECT_TEXT}]
    assert card["header"]["template"] == "grey"
    assert card["header"]["subtitle"]["content"] == "已断开"


def _patch_restart(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setattr(running_cards, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(restart, "_discard_stale_notice", lambda: None)
    monkeypatch.setattr(restart, "_publish_notice", lambda _text: None)
    monkeypatch.setattr(restart, "kill_tree", lambda _pid: None)
    monkeypatch.setattr(restart, "sweep_recorded", lambda: [])
    monkeypatch.setattr(restart, "sweep_orphan_mcp", lambda: [])
    monkeypatch.setattr(restart, "sweep_orphan_bridges", lambda: [])
    monkeypatch.setattr(restart, "_start_app", lambda: None)
    monkeypatch.setattr(restart, "_wait_for_run_lock", lambda _pids: True)


def test_flag_cleared_when_the_old_process_survives(monkeypatch: pytest.MonkeyPatch, tmp_path):
    _patch_restart(monkeypatch, tmp_path)
    proc = ProcInfo(1, 0, "py.exe", "app.py")
    monkeypatch.setattr(restart, "_running_apps", lambda: [proc])
    monkeypatch.setattr(restart, "app_roots", lambda _procs: [proc])
    monkeypatch.setattr(restart, "_wait_until_stopped", lambda: False)
    assert restart._stop_and_start() == 1
    assert not close_cards_requested()


def test_flag_kept_when_the_new_process_does_not_start(monkeypatch: pytest.MonkeyPatch, tmp_path):
    _patch_restart(monkeypatch, tmp_path)
    proc = ProcInfo(1, 0, "py.exe", "app.py")
    monkeypatch.setattr(restart, "_running_apps", lambda: [proc])
    monkeypatch.setattr(restart, "app_roots", lambda _procs: [proc])
    monkeypatch.setattr(restart, "_wait_until_stopped", lambda: True)
    monkeypatch.setattr(restart, "_wait_until_started", lambda _pids: [])
    assert restart._stop_and_start() == 1
    assert close_cards_requested()


def test_flag_not_armed_when_nothing_is_running(monkeypatch: pytest.MonkeyPatch, tmp_path):
    _patch_restart(monkeypatch, tmp_path)
    monkeypatch.setattr(restart, "_running_apps", lambda: [])
    monkeypatch.setattr(restart, "app_roots", lambda _procs: [])
    monkeypatch.setattr(restart, "_wait_until_stopped", lambda: True)
    monkeypatch.setattr(restart, "_wait_until_started", lambda _pids: [ProcInfo(2, 0, "pyw.exe", "app.py")])
    assert restart._stop_and_start() == 0
    assert not close_cards_requested()


def test_notice_file_is_not_the_close_flag():
    assert running_cards.flag_path().name == "restart_close_cards.flag"
    body = (ROOT / "bridge" / "system" / "restart.py").read_text(encoding="utf-8").split("def _stop_and_start", 1)[1]
    assert body.index("_discard_stale_notice()") < body.index("arm_close_cards()")
    assert body.index("arm_close_cards()") < body.index("kill_tree(")
