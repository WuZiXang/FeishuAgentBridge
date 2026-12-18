import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from bridge.codex.runtime import CodexRuntime
from bridge.config import AppConfig
from bridge.router import RuntimeRouter


def _run(runtime, tmp_path, script, *args, prompt="test", on_progress=None):
    cmd = [sys.executable, "-B", "-u", "-c", script, *args]
    return runtime._run_process(cmd, prompt, tmp_path, "chat", on_progress)


HOLDER = """
import time
from pathlib import Path
deadline = time.monotonic() + 6
while not Path('release').exists() and time.monotonic() < deadline:
    time.sleep(.02)
"""

CLI_WITH_HOLDER = """
import subprocess, sys
subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1]], stdin=subprocess.DEVNULL,
                 stdout=sys.stdout, stderr=sys.stderr)
print('{"type":"thread.started","thread_id":"pipe-test"}')
print('{"type":"item.completed","item":{"type":"agent_message","text":"done"}}')
print('{"type":"turn.completed"}', end='')
"""


def test_background_process_can_keep_both_pipes_after_turn(tmp_path, monkeypatch):
    readers = []
    original = subprocess.Popen

    def capture_pipes(*args, **kwargs):
        proc = original(*args, **kwargs)
        readers.extend(os.dup(stream.fileno()) for stream in (proc.stdout, proc.stderr))
        return proc

    runtime = CodexRuntime(AppConfig())
    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", capture_pipes)
            state, code, _, timeout = _run(runtime, tmp_path, CLI_WITH_HOLDER, HOLDER)
        assert (state.reply, state.completed, code, timeout) == ("done", True, 0, "")
        for fd in readers:
            # Would-block proves the grandchild still holds this writer. EOF would
            # let the old blocking loop pass the test without reproducing the bug.
            os.set_blocking(fd, False)
            with pytest.raises(BlockingIOError):
                os.read(fd, 1)
        assert not runtime.is_running("chat")
        assert not any(t.name == "codex_stderr" for t in threading.enumerate())
        second, code, _, _ = _run(runtime, tmp_path, "print('{\"type\":\"turn.completed\"}')")
        assert second.completed and code == 0
    finally:
        (tmp_path / "release").touch()
        for fd in readers:
            os.close(fd)


def test_slow_progress_and_split_final_event(tmp_path):
    # The CLI remains live after turn.completed, then splits a UTF-8 character
    # between writes and emits the final JSON object without a trailing newline.
    cli = r"""
import json, sys, time
from pathlib import Path
print('{"type":"turn.started"}')
deadline = time.monotonic() + 5
while not Path('progress').exists() and time.monotonic() < deadline:
    time.sleep(.01)
print('{"type":"turn.completed","usage":{"output_tokens":9}}')
msg = json.dumps({'type':'item.completed','item':{'type':'agent_message','text':sys.argv[1]}},
                 ensure_ascii=False).encode('utf-8')
split = msg.index(sys.argv[1].encode('utf-8')) + 1
sys.stdout.buffer.write(msg[:split])
time.sleep(.03)
sys.stdout.buffer.write(msg[split:])
"""
    seen = []

    def progress(note):
        seen.append(note)
        (tmp_path / "progress").touch()
        time.sleep(.1)

    state, code, _, _ = _run(CodexRuntime(AppConfig()), tmp_path, cli, "回执", on_progress=progress)
    assert seen and state.completed and code == 0
    assert state.reply == "回执" and state.usage == {"output_tokens": 9}


def test_large_prompt_and_stderr_can_flow_at_the_same_time(tmp_path):
    cli = r"""
import json, os, sys, threading
timer = threading.Timer(8, os._exit, args=(10,))
timer.start()
sys.stderr.buffer.write(b'x' * 256000 + b'END')
size = len(sys.stdin.buffer.read())
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':str(size)}}))
print('{"type":"turn.completed"}')
timer.cancel()
"""
    prompt = "测" * 100000
    state, code, stderr, _ = _run(CodexRuntime(AppConfig()), tmp_path, cli, prompt=prompt)
    assert code == 0 and state.completed and state.reply == str(len(prompt.encode()))
    assert stderr.endswith("END") and len(stderr) < 256000


def test_cli_can_close_stdin_early_and_still_return_a_result(tmp_path):
    cli = """
import os, time
os.close(0)
time.sleep(.2)
print('{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}')
print('{"type":"turn.completed"}')
"""
    state, code, _, _ = _run(CodexRuntime(AppConfig()), tmp_path, cli, prompt="x" * 256000)
    assert code == 0 and state.completed and not state.error and state.reply == "ok"


def test_feishu_closes_card_once_and_accepts_next_turn_with_open_writers(tmp_path, monkeypatch):
    from test_turn_flow import _Runtime, _bot, _event, _job
    from bridge.feishu import turn as feishu_turn

    runtime = CodexRuntime(AppConfig())
    bot, seen = _bot(tmp_path, RuntimeRouter(_Runtime(), runtime), monkeypatch)
    from bridge.feishu.media.attachments import outbox_dir

    bot.config.default_backend = "codex"
    bot.runtime._running = True
    monkeypatch.setattr(feishu_turn, "outbox_dir", outbox_dir)
    monkeypatch.setattr(runtime, "binary", lambda: Path(sys.executable))
    monkeypatch.setattr(runtime, "_mcp_args", lambda *args, **kwargs: [])
    cmd = [sys.executable, "-B", "-u", "-c", CLI_WITH_HOLDER, HOLDER]
    monkeypatch.setattr(runtime, "_command", lambda *args, **kwargs: cmd)
    monkeypatch.setattr(feishu_turn, "PROGRESS_HEARTBEAT_SEC", .02)
    try:
        for index in range(2):
            event = _event(f"test {index}")
            event.event.message.message_id = f"om_pipe_{index}"
            bot._process_message(_job(event))
            chat = event.event.message.chat_id
            assert bot.store.get(chat)["status"] == "idle", seen
            assert not runtime.is_running(chat)
            finals = [text for _, text, running in seen["patches"] if not running]
            assert finals == ["done"] * (index + 1)
            assert not seen["delivered"]
            count = len(seen["patches"])
            time.sleep(.06)
            assert len(seen["patches"]) == count
    finally:
        (tmp_path / "release").touch()
