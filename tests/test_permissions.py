import pytest

from bridge.system import svn_guard


@pytest.mark.parametrize(
    "args, write",
    [
        (["commit", "-m", "x"], True),
        (["ci", "a.txt"], True),
        (["--username", "u", "--password", "p", "commit"], True),
        (["import", "dir", "http://svn.example.org/x"], True),
        (["lock", "a.txt"], True),
        (["copy", "http://svn.example.org/trunk", "http://svn.example.org/branches/b", "-m", "x"], True),
        (["delete", "http://svn.example.org/x", "-m", "x"], True),
        (["mkdir", "https://svn.example.org/x"], True),
        (["propset", "--revprop", "-r", "5", "svn:log", "x"], True),
        (["update"], False),
        (["up", "-r", "100"], False),
        (["checkout", "http://svn.example.org/trunk", "wc"], False),
        (["log", "-l", "5", "http://svn.example.org/trunk"], False),
        (["diff"], False),
        (["status"], False),
        (["info", "http://svn.example.org/trunk"], False),
        (["switch", "http://svn.example.org/branches/b"], False),
        (["delete", "local.txt"], False),
        (["copy", "a.txt", "b.txt"], False),
        (["revert", "-R", "."], False),
        (["-m", "commit", "status"], False),
        ([], False),
    ],
)
def test_svn_write_detection(args, write):
    assert svn_guard.is_repo_write(args) is write


def test_svn_write_allowed_only_when_the_running_turn_has_the_capability(tmp_path):
    now = 1_000_000.0
    ws_a = str(tmp_path / "a")
    ws_b = str(tmp_path / "b")
    inside_a = str(tmp_path / "a" / "Assets")

    def state(*turns):
        return {"updated": now, "turns": [{"workspace": ws, "allowed": ok} for ws, ok in turns]}

    assert svn_guard.write_allowed(state((ws_a, True)), inside_a, now)
    assert not svn_guard.write_allowed(state((ws_a, False)), inside_a, now)
    # 同一个工作区里有一轮没权限，就不放行。
    assert not svn_guard.write_allowed(state((ws_a, True), (ws_a, False)), inside_a, now)
    # 别的工作区里没权限的人不影响这里。
    assert svn_guard.write_allowed(state((ws_a, True), (ws_b, False)), inside_a, now)
    # 当前目录不在任何一轮的工作区里：要所有在跑的轮次都有权限。
    outside = str(tmp_path / "elsewhere")
    assert svn_guard.write_allowed(state((ws_a, True)), outside, now)
    assert not svn_guard.write_allowed(state((ws_a, True), (ws_b, False)), outside, now)
    # 没有在跑的一轮、读不到状态、状态太旧：一律不放行。
    assert not svn_guard.write_allowed(state(), inside_a, now)
    assert not svn_guard.write_allowed(None, inside_a, now)
    assert not svn_guard.write_allowed(state((ws_a, True)), inside_a, now + svn_guard.STALE_SEC + 1)
    # 前缀相同但不是子目录，不算在里面。
    assert not svn_guard.write_allowed(state((ws_a, True), (ws_b, False)), ws_a + "x", now)


def test_svn_guard_blocks_and_passes_through_end_to_end(tmp_path, monkeypatch, capsys):
    """用一个假的 svn 走完整条路：替身目录、状态文件、放行和拒绝。"""
    fake = tmp_path / "fake_svn.cmd"
    fake.write_text("@echo off\r\necho REAL %*>>\"%~dp0ran.txt\"\r\n", encoding="ascii")
    guard = tmp_path / "guard"
    guard.mkdir()
    monkeypatch.setenv("FEISHU_SVN_GUARD_DIR", str(guard))
    (guard / "real_svn.txt").write_text(str(fake), encoding="utf-8")
    monkeypatch.setattr(svn_guard, "_state_path", guard / svn_guard.STATE_NAME)
    monkeypatch.setattr(svn_guard, "_turns", {})
    monkeypatch.chdir(tmp_path)

    def run(*args):
        code = svn_guard.main(list(args))
        return code, capsys.readouterr()

    # 没有任何一轮在跑：查看放行，上传拒绝。
    code, _out = run("status")
    assert code == 0
    code, out = run("commit", "-m", "x")
    assert code == 1 and "已拒绝" in out.err

    denied = svn_guard.enter(tmp_path, False)
    assert run("commit", "-m", "x")[0] == 1
    assert run("update")[0] == 0
    svn_guard.leave(denied)

    allowed = svn_guard.enter(tmp_path, True)
    assert run("commit", "-m", "x")[0] == 0
    svn_guard.leave(allowed)
    assert run("commit", "-m", "x")[0] == 1
    # 真正的 svn 只收到放行的那几次：一次查看、一次更新、一次有权限的上传。
    ran = (tmp_path / "ran.txt").read_text(encoding="ascii").split()
    assert ran.count("REAL") == 3
    assert ran.count("commit") == 1 and "status" in ran and "update" in ran


@pytest.mark.parametrize(
    "args, write",
    [
        (["mkdir", "^/newdir", "-m", "x"], True),
        (["copy", "^/trunk", "^/branches/x", "-m", "x"], True),
        (["delete", "^/branches/x", "-m", "x"], True),
        (["propset", "svn:ignore", "x", "^/trunk"], True),
        (["log", "^/trunk"], False),
        (["checkout", "^/trunk", "wc"], False),
        (["copy", "a^/b.txt", "c.txt"], False),
    ],
)
def test_svn_repo_relative_urls_count_as_repo_writes(args, write):
    assert svn_guard.is_repo_write(args) is write


def test_svn_targets_file_is_read_for_repo_urls(tmp_path):
    remote = tmp_path / "remote.txt"
    remote.write_text("^/branches/a\n", encoding="utf-8")
    local = tmp_path / "local.txt"
    local.write_text("a.txt\nb.txt\n", encoding="utf-8")
    assert svn_guard.is_repo_write(["delete", "--targets", str(remote), "-m", "x"])
    assert svn_guard.is_repo_write(["delete", f"--targets={remote}", "-m", "x"])
    assert not svn_guard.is_repo_write(["delete", "--targets", str(local)])
    # 清单读不出来时按会改仓库算。
    assert svn_guard.is_repo_write(["delete", "--targets", str(tmp_path / "missing.txt")])


def test_svn_state_failure_discards_old_grant(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    monkeypatch.setattr(svn_guard, "_state_path", path)
    monkeypatch.setattr(svn_guard, "_turns", {})
    ticket = svn_guard.enter(tmp_path, True)
    assert path.is_file()

    def fail(*args):
        raise OSError("cannot replace")

    monkeypatch.setattr(svn_guard.os, "replace", fail)
    with pytest.raises(OSError):
        svn_guard.leave(ticket)
    assert not path.exists()
    with pytest.raises(OSError):
        svn_guard.enter(tmp_path, True)
    assert not svn_guard._turns
