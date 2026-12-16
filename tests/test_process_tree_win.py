"""Reclaiming a window run's process tree on Windows (claunch-iw67w).

The memory guard ended a window holder at 90% by walking its descendants
with psutil or /proc. The daemon's tool environment has no psutil and
Windows has no /proc, so the walk answered the root alone: the daemon killed
the wrapper and cmd and UnrealBuildTool (1.9 GB) kept compiling. The walk
now reads a Toolhelp32 snapshot, ``end_tree`` reads the tree again after the
kill and names what is left, and ``window run`` puts its command in a
kill-on-close Job Object so the kernel ends the whole tree when the wrapper
dies.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

import pytest

from claude_launcher.daemon import memory_guard
from claude_launcher.daemon.window import WindowManager

WIN = pytest.mark.skipif(sys.platform != "win32", reason="Windows process trees and jobs")
# cmd -> cmd -> ping: root, a middle parent the daemon must end, a grandchild.
_CMD_TREE = ["cmd", "/c", "cmd", "/c", "ping", "-n", "30", "127.0.0.1"]


def _use(pct: float) -> None:
    total = 100 * 1024 ** 3
    memory_guard.set_reader(lambda: (total, int(total * (100 - pct) / 100)))


def _wait_until(pred, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def _reap(proc, timeout: float = 10.0) -> None:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(memory_guard, "_alive", lambda pid: False)
        memory_guard.end_tree(proc.pid, grace=0)
    try:
        proc.wait(timeout=timeout)
    except Exception:
        proc.kill()


# ---- the children map ------------------------------------------------------ #

def test_a_pid_born_before_its_listed_parent_is_not_a_descendant():
    # 12 was born before its listed parent 11 (a reused pid). 11 and 13
    # (born after, or unreadable) stay.
    entries = [(10, 1, 100), (11, 10, 200), (12, 11, 50), (13, 10, None)]
    kids = memory_guard._tree_children(entries)
    assert sorted(kids[10]) == [11, 13]
    assert 12 not in kids.get(11, [])


def test_only_descendants_of_the_root_are_ended():
    me = os.getpid()
    map_ = {1: [10, 20], 10: [me, 11], 11: [12], 20: [21]}   # 1 parent, 20/21 sibling branch
    killed = []

    def fake_kill(pid, sig):
        killed.append((pid, sig))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(memory_guard, "_table", lambda: (map_, {}))
        mp.setattr(memory_guard, "_alive", lambda pid: False)
        mp.setattr(memory_guard.os, "kill", fake_kill)
        sent, left = memory_guard.end_tree_report(10)
    ended = {p for p, _ in killed}
    assert ended == {10, 11, 12}                  # root and its descendants only
    assert not ({1, 20, 21, me} & ended)          # the parent, the sibling branch, this process
    assert sent == 3 and left == []


def test_the_parent_and_sibling_stay_alive_on_a_real_windows_tree():
    # The safety condition with real pids: end one cmd tree and a separate
    # process of the same test (and the test itself) are untouched.
    if sys.platform != "win32":
        pytest.skip("Windows process trees")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    tree_root = subprocess.Popen(_CMD_TREE, stdout=subprocess.DEVNULL)
    try:
        assert _wait_until(lambda: len(memory_guard.process_tree(tree_root.pid)) >= 3)
        _sent, left = memory_guard.end_tree_report(tree_root.pid, grace=0)
        assert left == []
        tree_root.wait(timeout=10)
        assert memory_guard._alive(other.pid), "a process outside the tree was ended"
        assert memory_guard._alive(os.getpid())
    finally:
        if other.poll() is None:
            other.kill()
            other.wait(timeout=10)
        _reap(tree_root)


def test_left_lists_the_descendants_that_stayed_alive():
    # 12 is still the same process when the tree is read again (same birth).
    map_ = {10: [11], 11: [12]}
    born = {10: 100, 11: 110, 12: 120}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(memory_guard, "_table", lambda: (map_, born))
        mp.setattr(memory_guard, "_alive", lambda pid: pid == 12)
        mp.setattr(memory_guard.os, "kill", lambda pid, sig: None)
        sent, left = memory_guard.end_tree_report(10, grace=0)
    assert sent == 3 and left == [12]


def _snapshots(monkeypatch, snaps):
    """_table answers each snapshot in turn; the last one repeats."""
    rest = list(snaps)
    calls = []

    def table():
        calls.append(1)
        snap = rest.pop(0) if len(rest) > 1 else rest[0]
        return snap

    monkeypatch.setattr(memory_guard, "_table", table)
    return calls


def test_a_reused_root_pid_is_neither_killed_nor_walked_again(monkeypatch):
    # s1433-bl review: first snapshot R(born 100) -> C(born 110); after the
    # SIGTERM R's pid is reused by another process (born 500) with a child
    # U(born 510). U is no descendant of this tree, and the new R is not
    # ended either; the re-read adds nothing.
    r, c, u = 4000, 4001, 4002
    first = ({4: [r], r: [c]}, {4: 90, r: 100, c: 110})
    later = ({777: [r], r: [u]}, {777: 480, r: 500, u: 510})
    _snapshots(monkeypatch, [first, later])
    killed = []
    monkeypatch.setattr(memory_guard.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(memory_guard, "_alive", lambda pid: True)
    sent, left = memory_guard.end_tree_report(r, grace=0)
    assert killed == [r, c]                  # once each: no second R, never U
    assert sent == 2 and u not in left and r not in left and c not in left
    assert left == []


def test_a_new_descendant_under_the_same_root_is_read_again_and_killed(monkeypatch):
    r, c, u = 4100, 4101, 4102
    first = ({r: [c]}, {r: 100, c: 110})
    later = ({r: [u]}, {r: 100, u: 510})
    _snapshots(monkeypatch, [first, later])
    alive = {r: True, c: True, u: True}
    killed = []

    def kill(pid, sig):
        killed.append(pid)
        alive[pid] = False

    monkeypatch.setattr(memory_guard.os, "kill", kill)
    monkeypatch.setattr(memory_guard, "_alive", lambda pid: alive.get(pid, False))
    _sent, left = memory_guard.end_tree_report(r, grace=0)
    assert killed == [r, c, u] and left == []


def test_a_reused_descendant_pid_is_not_killed_again(monkeypatch):
    r, c = 4200, 4201
    first = ({r: [c]}, {r: 100, c: 110})
    later = ({r: [c]}, {r: 100, c: 900})     # c's pid now another process
    _snapshots(monkeypatch, [first, later])
    alive = {r: True, c: True}               # c never dies: it is someone else now
    killed = []

    def kill(pid, sig):
        killed.append(pid)
        if pid == r:
            alive[r] = False                 # the root ended on SIGTERM

    monkeypatch.setattr(memory_guard.os, "kill", kill)
    monkeypatch.setattr(memory_guard, "_alive", lambda pid: alive.get(pid, False))
    _sent, left = memory_guard.end_tree_report(r, grace=0)
    assert killed == [r, c] and c not in left and r not in left


def test_an_unreadable_birth_time_is_never_the_same(monkeypatch):
    # Identity that cannot be confirmed (birth None: protected or another
    # user's process) is never acted on again, and the re-read adds nothing.
    r, c, u = 4300, 4301, 4302
    first = ({r: [c]}, {r: None, c: None})
    later = ({r: [u]}, {r: None, u: None})
    _snapshots(monkeypatch, [first, later])
    killed = []
    monkeypatch.setattr(memory_guard.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(memory_guard, "_alive", lambda pid: True)
    sent, left = memory_guard.end_tree_report(r, grace=0)
    assert killed == [r, c] and sent == 2 and left == []
    assert u not in killed and killed.count(r) == 1


# ---- the reclaim notice ---------------------------------------------------- #

def test_the_notice_names_the_children_left_alive():
    holder = {"grant_id": "g1", "cls": "targeted", "label": "ed5-ubt2"}
    assert "자식 남음" not in memory_guard.holder_notice(holder, 91, [])
    notice = memory_guard.holder_notice(holder, 91, [4242, 4343])
    assert "자식 남음: pid 4242, 4343" in notice


def test_the_clock_tells_the_session_what_stayed_alive(tmp_path, caplog):
    delivered = []

    class Session:
        exited = False

        async def deliver(self, text):
            delivered.append(text)

    class Manager:
        def get(self, name):
            return Session()

    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)

    async def run():
        _use(92)
        grant = await w.acquire("targeted", session="s1", pid=424242, label="ed5-ubt2")
        assert grant["granted"]
        clock = memory_guard.MemoryGuardClock(w, manager=Manager(),
                                              ender=lambda pid: (2, [5555]))
        ended = await clock.tick()
        assert [h["grant_id"] for h in ended] == [grant["grant_id"]]

    with caplog.at_level("WARNING", logger="claude_launcher.daemon.memory_guard"):
        asyncio.run(run())
    assert delivered and "자식 남음: pid 5555" in delivered[0]
    assert "자식 남음: pid 5555" in caplog.text


def test_a_plain_count_from_an_ender_still_works(tmp_path):
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)
    _use(92)

    async def run():
        await w.acquire("targeted", session=None, pid=424243, label="x")
        return await memory_guard.MemoryGuardClock(w, ender=lambda pid: 1).tick()

    assert len(asyncio.run(run())) == 1


# ---- Windows: the real tree ------------------------------------------------ #

@WIN
def test_the_tree_walk_finds_cmd_grandchildren_without_psutil(monkeypatch):
    from claude_launcher.daemon import sysperf

    monkeypatch.setattr(sysperf, "_psutil", lambda: None)   # the daemon's tool env
    proc = subprocess.Popen(_CMD_TREE, stdout=subprocess.DEVNULL)
    try:
        assert _wait_until(lambda: len(memory_guard.process_tree(proc.pid)) >= 3)
        tree = memory_guard.process_tree(proc.pid)
        assert all(memory_guard._alive(p) for p in tree)
        sent, left = memory_guard.end_tree_report(proc.pid, grace=0)
        assert sent >= 3 and left == []
        assert _wait_until(lambda: not any(memory_guard._alive(p) for p in tree))
    finally:
        _reap(proc)


@WIN
def test_window_run_command_ends_the_tree_when_its_wrapper_is_killed():
    # The daemon ends the wrapper pid (here: helper.kill()): the job handle
    # the wrapper held closes and cmd -> cmd -> ping go with it.
    helper = subprocess.Popen(
        [sys.executable, "-c",
         "from claude_launcher import test_window; "
         "test_window.run_command(['cmd', '/c', 'cmd', '/c', 'ping', '-n', '30', "
         "'127.0.0.1'])"],
        stdout=subprocess.DEVNULL,
    )
    try:
        assert _wait_until(lambda: len(memory_guard.process_tree(helper.pid)) >= 3)
        tree = memory_guard.process_tree(helper.pid)
        helper.kill()                      # NOT closing any outer job handle
        helper.wait(timeout=10)
        assert _wait_until(lambda: not any(memory_guard._alive(p) for p in tree[1:]))
    finally:
        _reap(helper)


@WIN
def test_a_nested_job_works_inside_an_outer_job():
    # A window run started by a session harness (which memory_limit puts in a
    # job, or which inherits one) is already in a job. Its own job is a
    # nested job, and killing the wrapper ends the tree through it.
    from claude_launcher.daemon import win_job

    outer = win_job.ProcessJob.create()
    assert outer is not None
    helper = subprocess.Popen(
        [sys.executable, "-c",
         "from claude_launcher import test_window; "
         "test_window.run_command(['cmd', '/c', 'cmd', '/c', 'ping', '-n', '30', "
         "'127.0.0.1'])"],
        stdout=subprocess.DEVNULL,
    )
    assert outer.assign(helper.pid)
    try:
        assert _wait_until(lambda: len(memory_guard.process_tree(helper.pid)) >= 3)
        tree = memory_guard.process_tree(helper.pid)
        helper.kill()
        helper.wait(timeout=10)
        assert _wait_until(lambda: not any(memory_guard._alive(p) for p in tree[1:]))
    finally:
        _reap(helper)
        outer.close()


@WIN
def test_a_refused_job_falls_back_to_running_the_command(monkeypatch, tmp_path):
    from claude_launcher import test_window
    from claude_launcher.daemon import win_job

    monkeypatch.setattr(win_job.ProcessJob, "create", classmethod(lambda cls: None))
    assert test_window.run_command(
        [sys.executable, "-c", "import sys; sys.exit(3)"]) == 3


@WIN
def test_a_command_that_leaves_a_child_behind_takes_it_when_it_ends(tmp_path, capsys):
    # The job is closed when the command exits: a child it left running does
    # not outlive the window run. It is reported (stderr and result info),
    # and the command's own exit code is kept (claunch-brdp5): resident
    # build helpers are normal and must not fail a build.
    from claude_launcher import test_window

    marker = str(tmp_path / "left.pid")
    code = ("import subprocess, sys, time;"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']);"
            "open(sys.argv[1], 'w').write(str(c.pid))")
    try:
        code_rc, info = test_window.run_command_report(
            [sys.executable, "-c", code, marker])
        err = capsys.readouterr().err
        pid = int(open(marker, encoding="ascii").read())
        assert code_rc == 0
        assert set(info) == {"left_by_command", "ended_by_job"}
        assert info["ended_by_job"] is True and pid in info["left_by_command"]
        assert "the job ended them" in err and f"pid {pid}" in err
        assert _wait_until(lambda: not memory_guard._alive(pid))
    finally:
        if os.path.exists(marker):
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(memory_guard, "_alive", lambda pid: False)
                memory_guard.end_tree(pid, grace=0)
            os.remove(marker)


@WIN
def test_a_command_that_leaves_nothing_reports_nothing(capsys):
    from claude_launcher import test_window

    assert test_window.run_command_report([sys.executable, "-c", "pass"]) == (0, {})
    assert capsys.readouterr().err == ""


@WIN
def test_a_process_the_job_cannot_end_is_reported_as_still_alive(capsys):
    # The real process is a Windows sleeper the fake job never ends. A
    # process alive after job.close is the real leftover: it is reported in
    # stderr and info, and turns a zero exit into LEFTOVER_EXIT (a non-zero
    # command code is kept).
    from claude_launcher import test_window
    from claude_launcher.daemon import win_job

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])

    class _StuckJob:
        closed = False

        def assign(self, pid):
            return True

        def running_members(self):
            return [] if self.closed else [sleeper.pid]

        def close(self):
            self.closed = True

    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(win_job.ProcessJob, "create",
                       classmethod(lambda cls: _StuckJob()))
            rc, info = test_window.run_command_report([sys.executable, "-c", "pass"])
        err = capsys.readouterr().err
        assert rc == test_window.LEFTOVER_EXIT == 86
        assert info == {"left_by_command": [sleeper.pid], "ended_by_job": False,
                        "still_alive": [sleeper.pid]}
        assert "STILL ALIVE" in err and f"pid {sleeper.pid}" in err
        assert memory_guard._alive(sleeper.pid)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(win_job.ProcessJob, "create",
                       classmethod(lambda cls: _StuckJob()))
            rc, info = test_window.run_command_report(
                [sys.executable, "-c", "import sys; sys.exit(5)"])
        assert rc == 5 and info["still_alive"] == [sleeper.pid]
        capsys.readouterr()
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)
