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


#: A stand-in pytest that starts the watcher, starts a marked child and an
#: unmarked one, prints both pids and exits *normally* -- the other half of
#: the contract (the incident's processes were found long after runs that had
#: ended normally).
NORMAL_EXIT = textwrap.dedent("""
    import os, subprocess, sys
    sys.path.insert(0, sys.argv[1])
    import _run_reaper
    mark = sys.argv[2]
    os.environ[_run_reaper.MARK_ENV] = mark
    _run_reaper.start_watcher(mark)
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    marked = subprocess.Popen(sleeper, start_new_session=True)
    env = {k: v for k, v in os.environ.items() if k != _run_reaper.MARK_ENV}
    stranger = subprocess.Popen(sleeper, env=env, start_new_session=True)
    print(marked.pid, stranger.pid, flush=True)
""")

#: A stand-in pytest whose watcher knows the run's base temp: it starts one
#: child with its environment built from scratch whose argv names a path under
#: that root, and one such child that names nothing. The stand-in is killed.
KILLED_UNMARKED = textwrap.dedent("""
    import os, subprocess, sys, time
    sys.path.insert(0, sys.argv[1])
    import _run_reaper
    mark, root = sys.argv[2], sys.argv[3]
    os.environ[_run_reaper.MARK_ENV] = mark
    _run_reaper.start_watcher(mark, [root])
    cfg = os.path.join(root, "server.cfg")
    open(cfg, "w").close()
    env = {"PATH": os.environ.get("PATH", "")}
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    under = subprocess.Popen(sleeper + ["--config", cfg], env=env, start_new_session=True)
    stranger = subprocess.Popen(sleeper, env=env, start_new_session=True)
    print(under.pid, stranger.pid, flush=True)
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


def test_a_run_that_exits_normally_ends_its_marked_children():
    """The watcher runs when the write end closes for any reason -- a normal
    exit as well as SIGKILL (claunch-8o0my). Only the killed path was pinned;
    the 42-hour processes were found under runs that had ended normally."""
    mark = f"reaper-test-{os.getpid()}-{os.urandom(4).hex()}"
    stand_in = subprocess.Popen(
        [sys.executable, "-c", NORMAL_EXIT, str(HERE), mark],
        stdout=subprocess.PIPE, text=True)
    marked = stranger = None
    try:
        marked, stranger = map(int, stand_in.stdout.readline().split())
        assert stand_in.wait(timeout=30) == 0
        assert _gone(marked), "a marked child outlived its normally-ended run"
        assert _alive(stranger), "an unmarked process was killed"
    finally:
        if stand_in.poll() is None:
            stand_in.kill()
        _run_reaper.kill(mark)
        for pid in (marked, stranger):
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass


def test_a_killed_run_ends_an_unmarked_child_under_its_base_temp(tmp_path):
    """A child whose environment was built from scratch has no mark, and the
    session-end check cannot run after SIGKILL; the roots the watcher is given
    are the only thing that ends it (claunch-8o0my). A child in the same
    scrubbed environment that names nothing under the root survives, and the
    watcher itself is never listed as a leftover of its own run."""
    mark = f"reaper-test-{os.getpid()}-{os.urandom(4).hex()}"
    root = tmp_path / "basetemp"
    root.mkdir()
    stand_in = subprocess.Popen(
        [sys.executable, "-c", KILLED_UNMARKED, str(HERE), mark, str(root)],
        stdout=subprocess.PIPE, text=True)
    under = stranger = None
    try:
        under, stranger = map(int, stand_in.stdout.readline().split())
        assert _run_reaper.marked(mark) == [], "a scrubbed child carries the mark"
        found = _run_reaper.leftovers(mark, [str(root)], grace=0)
        assert any(line.startswith(f"{under}:") for line in found)
        assert not any("--reaper-root=" in line for line in found), found

        stand_in.send_signal(signal.SIGKILL)
        stand_in.wait(timeout=10)

        assert _gone(under), "an unmarked child under the base temp outlived the killed run"
        assert _alive(stranger), "a scrubbed child outside the root was killed"
    finally:
        if stand_in.poll() is None:
            stand_in.kill()
        _run_reaper.kill(mark, [str(root)])
        for pid in (under, stranger):
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass


def test_the_conftest_gives_the_watcher_the_run_base_temp(monkeypatch, tmp_path):
    """The wiring, not just the library: the session start hands the run's base
    temp to the watcher (claunch-8o0my). Without the roots the crash path has
    nothing to find an unmarked child by."""
    import types

    import conftest

    calls = []

    def fake_start(mark, roots=()):
        calls.append((mark, list(roots)))
        return object()

    monkeypatch.setattr(conftest._run_reaper, "start_watcher", fake_start)
    monkeypatch.setattr(conftest, "_run_watcher", None)
    config = types.SimpleNamespace(
        _tmp_path_factory=types.SimpleNamespace(getbasetemp=lambda: tmp_path))
    conftest._start_run_watcher(types.SimpleNamespace(config=config))
    assert calls == [(conftest.PTYHOST_OWNER, [str(tmp_path)])]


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


#: A stand-in pytest whose own argv names its root only through the
#: arguments under test (``sys.argv[3:]``; the root itself comes in the
#: environment) and
#: that ends the way pytest does: its watcher's pipe closes while it is still
#: shutting down. Exits 0 when nothing kills it.
SELF_NAMING = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    import _run_reaper
    mark, root = sys.argv[2], os.environ.pop("REAPER_TEST_ROOT")
    os.environ[_run_reaper.MARK_ENV] = mark
    watcher = _run_reaper.start_watcher(mark, [root])
    watcher.stdin.close()   # pytest's shutdown: the pipe closes first
    time.sleep(3)           # ... and the process is still there
    sys.exit(0)
""")

#: Starts the stand-in and exits with its code; its own argv carries the
#: stand-in's arguments, so it names the root too (``uv run pytest ...``).
WRAPPER = ("import subprocess, sys; "
           "sys.exit(subprocess.call([sys.executable] + sys.argv[1:]))")


@pytest.mark.parametrize("names_root", [
    pytest.param(lambda root: ["--basetemp", root], id="basetemp-two-args"),
    pytest.param(lambda root: [f"--basetemp={root}"], id="basetemp-equals"),
    pytest.param(lambda root: ["--junit-xml", os.path.join(root, "x.xml")],
                 id="other-option"),
])
def test_the_watcher_never_kills_the_pytest_it_watches(tmp_path, names_root):
    """claunch-0o5rb: tests/test_sweep.py ran an inner pytest with
    ``--basetemp <path>`` as two arguments. The path argument matched the
    watcher's root, the pipe closed during the inner pytest's shutdown, and
    its own watcher SIGKILLed it (exit -9 after a complete summary). Neither
    the watched process nor its ancestors are leftovers, whatever argument
    names the root."""
    mark = f"reaper-test-{os.getpid()}-{os.urandom(4).hex()}"
    root = tmp_path / "basetemp"
    root.mkdir()
    proc = subprocess.run(
        [sys.executable, "-c", WRAPPER, "-c", SELF_NAMING, str(HERE), mark,
         *names_root(str(root))],
        env={**os.environ, "REAPER_TEST_ROOT": str(root)},
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (proc.returncode, proc.stderr)


def test_under_skips_both_basetemp_forms(tmp_path):
    root = str(tmp_path)
    assert not _run_reaper._under(["pytest", "--basetemp", root, "tests"], [root])
    assert not _run_reaper._under(["pytest", f"--basetemp={root}", "tests"], [root])
    assert _run_reaper._under(
        ["pytest", "--basetemp", root, "--junit-xml", os.path.join(root, "j.xml")],
        [root])
