import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bridge.system import single_instance

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(os.name != "nt", reason="运行锁只在 Windows 上加")

HOLDER = (
    "import sys, time; sys.path.insert(0, sys.argv[1]);"
    "from pathlib import Path; from bridge.system import single_instance;"
    "print(int(single_instance.acquire(Path(sys.argv[2]))), flush=True); time.sleep(60)"
)


def _spawn(lock: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-c", HOLDER, str(ROOT), str(lock)],
        stdout=subprocess.PIPE,
        text=True,
    )


def test_second_copy_is_refused_until_the_first_exits(tmp_path):
    lock = tmp_path / "state" / "bridge.lock"
    first = _spawn(lock)
    try:
        assert first.stdout.readline().strip() == "1"
        # 另一份进程占着时占不到，也不改写里面的进程号。
        assert not single_instance.acquire(lock)
        assert single_instance.holder_pid(lock) == first.pid
        second = _spawn(lock)
        try:
            assert second.stdout.readline().strip() == "0"
        finally:
            second.kill()
            second.wait(timeout=10)
    finally:
        # 直接结束进程，不走正常退出。锁也要放开。
        first.kill()
        first.wait(timeout=10)
    deadline = time.monotonic() + 5
    while not single_instance.acquire(lock) and time.monotonic() < deadline:
        time.sleep(0.1)
    try:
        assert single_instance.acquire(lock)
        assert single_instance.holder_pid(lock) == os.getpid()
    finally:
        single_instance.release(lock)
