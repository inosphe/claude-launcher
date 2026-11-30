"""The run reaper ends a killed pytest's processes in other sessions (claunch-8o0my).

A stand-in "pytest" (a Python process with its own owner mark and its own
watcher) starts the shape that was left behind on 2026-11-30: a child in a new
session that starts a grandchild in yet another session, both carrying the
mark, plus one unmarked process. The stand-in is then SIGKILLed, so nothing of
its own runs afterwards.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import _run_reaper

pytestmark = pytest.mark.skipif(
    not _run_reaper.supported() or not hasattr(os, "fork"),
    reason="the reaper reads /proc/<pid>/environ and detaches with fork")

HERE = Path(__file__).resolve().parent

#: The stand-in pytest. Prints "<marked child> <marked grandchild> <unmarked>"
#: and sleeps until killed.
STAND_IN = textwrap.dedent("""
    import os, subprocess, sys, time
    sys.path.insert(0, sys.argv[1])
    import _run_reaper
    mark = sys.argv[2]
    os.environ[_run_reaper.MARK_ENV] = mark
    _run_reaper.start_watcher(mark)
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    # the daemon: its own session, and it starts the PTY host in another
    daemon = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess, sys, time\\n"
         "p = subprocess.Popen(sys.argv[1:], start_new_session=True)\\n"
         "print(p.pid, flush=True)\\n"
         "time.sleep(600)\\n"] + sleeper,
        start_new_session=True, stdout=subprocess.PIPE, text=True)
    grandchild = int(daemon.stdout.readline())
    env = {k: v for k, v in os.environ.items() if k != _run_reaper.MARK_ENV}
    stranger = subprocess.Popen(sleeper, env=env, start_new_session=True)
    print(daemon.pid, grandchild, stranger.pid, flush=True)
    time.sleep(600)
""")


def _alive(pid: int) -> bool:
    return _run_reaper._alive(pid)


def _gone(pid: int, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


def test_a_killed_runs_processes_in_other_sessions_are_ended():
    mark = f"reaper-test-{os.getpid()}-{os.urandom(4).hex()}"
    stand_in = subprocess.Popen(
        [sys.executable, "-c", STAND_IN, str(HERE), mark],
        stdout=subprocess.PIPE, text=True)
    stranger = None
    try:
        daemon, grandchild, stranger = map(int, stand_in.stdout.readline().split())
        assert set(_run_reaper.marked(mark)) >= {daemon, grandchild}
        assert stranger not in _run_reaper.marked(mark)

        stand_in.send_signal(signal.SIGKILL)
        stand_in.wait(timeout=10)

        assert _gone(daemon), "the marked child outlived the killed run"
        assert _gone(grandchild), "the marked grandchild outlived the killed run"
        assert _alive(stranger), "an unmarked process was killed"
    finally:
        if stand_in.poll() is None:
            stand_in.kill()
        _run_reaper.kill(mark)
        if stranger:
            try:
                os.kill(stranger, signal.SIGKILL)
            except OSError:
                pass


def test_leftovers_names_a_process_by_its_argv_under_the_base_temp(tmp_path):
    """A child whose environment was built from scratch has no mark; its argv
    naming a path under the base temp still finds it."""
    target = tmp_path / "server.cfg"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)", "--config", str(target)],
        env={"PATH": os.environ.get("PATH", "")}, start_new_session=True)
    try:
        mark = f"reaper-test-{os.urandom(4).hex()}"
        found = _run_reaper.leftovers(mark, [str(tmp_path)], grace=0)
        assert any(line.startswith(f"{proc.pid}:") for line in found)
        assert _run_reaper.leftovers(mark, [str(tmp_path / "elsewhere")], grace=0) == []
        assert proc.pid in _run_reaper.kill(mark, [str(tmp_path)])
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
