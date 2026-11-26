"""The running worker's status file (claunch-i5bqz.2)."""

from __future__ import annotations

import os
import time

from claude_launcher import worker_status as ws


def test_write_read_and_fresh(tmp_path):
    f = tmp_path / "status.json"
    now = time.time()
    ws.write({"pid": os.getpid(), "written_at": now, "interval": 2.0}, f)
    assert ws.read(f)["pid"] == os.getpid()
    assert ws.fresh(f, now=now + 5) is not None
    assert ws.fresh(f, now=now + 7) is None  # more than 3 intervals old


def test_a_dead_writer_is_not_fresh(tmp_path):
    f = tmp_path / "status.json"
    ws.write({"pid": 999999, "written_at": time.time(), "interval": 15}, f)
    assert ws.fresh(f, alive=lambda pid: False) is None
    assert ws.fresh(f, alive=lambda pid: True) is not None


def test_missing_or_broken_file_is_not_fresh(tmp_path):
    assert ws.fresh(tmp_path / "none.json") is None
    (tmp_path / "bad.json").write_text("{nope")
    assert ws.read(tmp_path / "bad.json") is None
    (tmp_path / "odd.json").write_text('{"written_at": "x"}')
    assert ws.fresh(tmp_path / "odd.json") is None


def test_remove_only_takes_its_own_file(tmp_path):
    f = tmp_path / "status.json"
    ws.write({"pid": 1, "written_at": time.time()}, f)
    ws.remove(f, pid=2)
    assert f.exists()
    ws.remove(f, pid=1)
    assert not f.exists()
    ws.remove(f, pid=1)  # already gone


def test_pid_alive_on_posix():
    assert ws.pid_alive(os.getpid(), os_name="posix")
    assert not ws.pid_alive(0) and not ws.pid_alive(None)


class Kernel32:
    def __init__(self, handle=5, ok=True, code=259):
        self.handle, self.ok, self.code = handle, ok, code
        self.closed = []

    def OpenProcess(self, access, inherit, pid):
        return self.handle

    def GetExitCodeProcess(self, handle, ref):
        ref.value = self.code
        return self.ok

    def CloseHandle(self, handle):
        self.closed.append(handle)


def test_pid_alive_on_windows_branches():
    k = Kernel32()
    assert ws.pid_alive(42, os_name="nt", kernel32=k) and k.closed == [5]
    assert not ws.pid_alive(42, os_name="nt", kernel32=Kernel32(code=0))
    assert not ws.pid_alive(42, os_name="nt", kernel32=Kernel32(handle=0))
    assert not ws.pid_alive(42, os_name="nt", kernel32=Kernel32(ok=False))
