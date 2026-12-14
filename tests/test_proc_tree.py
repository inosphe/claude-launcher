"""The serve fixtures' process-tree cleanup, measured without processes
(claunch-4d3qx 3), and the test mark on a real serve's argv (4d3qx 1).

``tests/_proc_tree.kill_tree`` takes its process table, ``stat``, signals and
group lookup as parameters, so the order of the five steps and the start-time
check run here against a table; one real process path is measured in
``tests/test_bd_serve_orphan_reclaim.py`` (claunch-j27nu P2).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

import _proc_tree
from claude_launcher import posix_shell

posix_only = pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")


def test_descendants_walk_the_whole_tree_and_keep_start_times():
    table = {10: (1, 100), 11: (10, 110), 12: (11, 120), 13: (1, 130), 14: (12, 140)}
    assert _proc_tree.descendants([10], table) == {11: 110, 12: 120, 14: 140}
    assert _proc_tree.descendants([13], table) == {}


class World:
    """A process table the fake signals act on, with a log of every call."""

    def __init__(self, table, groups):
        self.table = dict(table)
        self.groups = dict(groups)
        self.log = []

    def stat(self, pid):
        return self.table.get(pid)

    def kill(self, pid, sig):
        self.log.append(("kill", pid, sig))
        self.table.pop(pid, None)

    def killpg(self, pgid, sig):
        self.log.append(("killpg", pgid, sig))
        if sig == signal.SIGKILL:
            for pid in [p for p, g in self.groups.items() if g == pgid]:
                self.table.pop(pid, None)

    def getpgid(self, pid):
        if pid not in self.table:
            raise ProcessLookupError(pid)
        return self.groups[pid]


@posix_only
def test_term_to_the_group_first_then_kill_what_is_left_by_start_time():
    # 20 leads group 20; its child 21 moved to group 30 (the shape a group
    # kill alone misses); 22 is in 20's group.
    world = World({20: (1, 200), 21: (20, 210), 22: (20, 220)},
                  {20: 20, 21: 30, 22: 20})

    def wait_exit(_timeout):
        # The grace passes: the root ignored SIGTERM, and 22 was replaced by
        # an unrelated process that reused its pid (another start time).
        world.table[22] = (1, 999)
        world.groups[22] = 99           # the new process is in a group of its own

    _proc_tree.kill_tree(20, grace=0, table=lambda: dict(world.table), stat=world.stat,
                         kill=world.kill, killpg=world.killpg, getpgid=world.getpgid,
                         wait_exit=wait_exit, own_group=1)

    assert world.log[0] == ("killpg", 20, signal.SIGTERM)
    kills = world.log[1:]
    assert ("killpg", 30, signal.SIGKILL) in kills, "the child's own group was not killed"
    assert ("killpg", 20, signal.SIGKILL) in kills
    assert ("kill", 22, signal.SIGKILL) not in kills, "a reused pid was killed"
    assert all(sig == signal.SIGKILL for _what, _pid, sig in kills)
    assert 21 not in world.table and 20 not in world.table
    assert world.table == {22: (1, 999)}


@posix_only
def test_a_process_started_during_the_grace_is_collected_too():
    world = World({40: (1, 400)}, {40: 40, 41: 50})

    def wait_exit(_timeout):
        world.table[41] = (40, 410)     # started after the first collection

    _proc_tree.kill_tree(40, grace=0, table=lambda: dict(world.table), stat=world.stat,
                         kill=world.kill, killpg=world.killpg, getpgid=world.getpgid,
                         wait_exit=wait_exit, own_group=1)
    assert ("killpg", 50, signal.SIGKILL) in world.log
    assert world.table == {}


@posix_only
def test_the_callers_own_group_is_never_killed():
    world = World({60: (1, 600), 61: (60, 610)}, {60: 60, 61: 7})
    _proc_tree.kill_tree(60, grace=0, table=lambda: dict(world.table), stat=world.stat,
                         kill=world.kill, killpg=world.killpg, getpgid=world.getpgid,
                         wait_exit=lambda t: None, own_group=7)
    assert ("killpg", 7, signal.SIGKILL) not in world.log
    assert ("kill", 61, signal.SIGKILL) in world.log


def test_the_mark_names_session_worker_and_pid(monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    assert _proc_tree._serve_mark() == f"claunch-test-s1-gw3-{os.getpid()}"
    monkeypatch.delenv("CLAUNCH_SESSION")
    monkeypatch.delenv("PYTEST_XDIST_WORKER")
    assert _proc_tree._serve_mark() == f"claunch-test-nosession-main-{os.getpid()}"


# --------------------------------------------------------------------------- #
# the real serve's argv[0]: a marked wrapper first on PATH (tests only)
# --------------------------------------------------------------------------- #
def test_the_wrapper_runs_the_real_binary_with_the_marked_argv0(tmp_path):
    """One process: a stand-in ``real`` binary named ``bd`` (``sleep``),
    found on PATH through the wrapper, shows the marked path as argv[0] in
    the same pid; the base name the reaper compares stays ``bd``."""
    sleep = shutil.which("sleep")
    if sleep is None or os.name == "nt" or posix_shell.find_posix_bash() is None:
        pytest.skip("needs sleep and bash")
    real = tmp_path / "real" / "bd"
    real.parent.mkdir()
    real.symlink_to(sleep)
    wrapper = _proc_tree.write_marked_wrapper(tmp_path / "marks", real)
    env = {**os.environ, "PATH": f"{wrapper.parent}{os.pathsep}{os.environ['PATH']}"}
    proc = subprocess.Popen(["bd", "30"], env=env, stdin=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 5
        argv = []
        while time.monotonic() < deadline:
            raw = Path(f"/proc/{proc.pid}/cmdline").read_bytes()
            argv = [a for a in raw.decode().split("\0") if a]
            if argv[:1] == [str(wrapper)]:
                break
            time.sleep(0.02)
        assert argv == [str(wrapper), "30"], argv
        assert wrapper.parent.name == _proc_tree.SERVE_MARK
        assert os.path.basename(argv[0]) == "bd"
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_the_fixture_puts_the_wrapper_first_on_path(marked_bd_on_path):
    assert shutil.which("bd") == str(marked_bd_on_path)
    assert marked_bd_on_path.parent.name == _proc_tree.SERVE_MARK
    out = subprocess.run(["bd", "version"], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "bd version" in out.stdout
