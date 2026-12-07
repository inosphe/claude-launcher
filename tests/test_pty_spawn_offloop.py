"""A shell PTY spawn neither forks the daemon's whole memory nor holds the loop.

The session shell's WebSocket spawned its child on the event loop, and the
spawn's ``preexec_fn`` took CPython off its vfork path: the plain fork copied
the daemon's page tables and stopped the loop for 2.77 s on the live daemon
(claunch-lrt95.17). The child now takes its session and controlling terminal
through ``setsid -c`` (when that ``setsid`` can), and the teardown and spawn
run on a worker thread under the shell's start lock.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import time

import pytest
from aiohttp import WSMsgType, test_utils

from claude_launcher.daemon import clipty, pty_backend
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="needs a POSIX pty"
)

REPL = [sys.executable, "-i", "-u", "-q"]
BEARER = {"Authorization": "Bearer sekrit"}
SPAWN_DELAY = 0.5
LAG_LIMIT = 0.2


def _slow_spawn(monkeypatch, calls: list):
    real = pty_backend.spawn_local

    def slow(argv, **kw):
        calls.append(("spawn", time.monotonic()))
        time.sleep(SPAWN_DELAY)
        return real(argv, **kw)

    monkeypatch.setattr(pty_backend, "spawn_local", slow)


async def _max_lag(stop: asyncio.Event, tick: float = 0.02) -> float:
    worst = 0.0
    while not stop.is_set():
        before = time.monotonic()
        await asyncio.sleep(tick)
        worst = max(worst, time.monotonic() - before - tick)
    return worst


async def _init_frame(sock) -> dict:
    while True:
        msg = await asyncio.wait_for(sock.receive(), 30)
        if msg.type == WSMsgType.TEXT:
            return msg.json()


def test_a_slow_spawn_leaves_the_loop_free_and_two_viewers_start_one_child(
    home, monkeypatch, tmp_path
):
    """Two viewers open the shell's socket at once while each spawn takes
    0.5 s: the loop keeps ticking (< 0.2 s late) and one child starts."""
    calls: list = []
    _slow_spawn(monkeypatch, calls)

    async def run():
        shell = clipty.ShellPty(argv=REPL, cwd=str(tmp_path))
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), shell=shell)
        client = test_utils.TestClient(test_utils.TestServer(app))
        await client.start_server()
        stop = asyncio.Event()
        lag = asyncio.ensure_future(_max_lag(stop))
        try:
            ws1, ws2 = await asyncio.gather(
                client.ws_connect("/api/cli/ws", headers=BEARER),
                client.ws_connect("/api/cli/ws", headers=BEARER),
            )
            init1, init2 = await _init_frame(ws1), await _init_frame(ws2)
            stop.set()
            worst = await lag
            await ws1.close()
            await ws2.close()
        finally:
            stop.set()
            await client.close()
        return worst, init1, init2

    worst, init1, init2 = asyncio.run(run())
    assert worst < LAG_LIMIT, f"the loop stalled {worst:.3f}s during the spawn"
    assert len(calls) == 1, f"{len(calls)} children spawned for one shell"
    assert init1["pid"] == init2["pid"] and init1["exited"] is False


def test_restarts_under_the_lock_retire_before_they_spawn_and_take_turns(
    monkeypatch, tmp_path
):
    """A restart racing a start, the pane's restart control and a second
    restart: each retires the child before it before spawning its own, one
    at a time, and the control frame finds the child alive and stands down."""
    events: list = []
    real_spawn = pty_backend.spawn_local
    real_retire = clipty.ShellPty._retire_child

    def spawn(argv, **kw):
        events.append("spawn+")
        time.sleep(0.2)
        pty = real_spawn(argv, **kw)
        events.append(f"spawn-{pty.pid}")
        return pty

    def retire(pty, reader):
        if pty is not None:
            events.append(f"retire-{pty.pid}")
        real_retire(pty, reader)

    monkeypatch.setattr(pty_backend, "spawn_local", spawn)
    monkeypatch.setattr(clipty.ShellPty, "_retire_child", staticmethod(retire))

    async def run():
        shell = clipty.ShellPty(argv=REPL, cwd=str(tmp_path))
        try:
            started, control, again = await asyncio.gather(
                shell.start_once(),
                shell.restart(only_if_exited=True),
                shell.restart(),
            )
            return started, control, again, shell.pid
        finally:
            await shell.shutdown()

    started, control, again, last = asyncio.run(run())
    assert started is True
    assert control is None, "the restart control replaced a live child"
    assert again is True
    spawned = [e for e in events if e.startswith("spawn-")]
    assert len(spawned) == 2, events
    first = spawned[0].split("-")[1]
    # Strictly one at a time, and the first child is gone before the second
    # spawn begins.
    assert events == ["spawn+", f"spawn-{first}", f"retire-{first}",
                      "spawn+", f"spawn-{last}"], events


def test_a_cancelled_viewer_does_not_orphan_the_child_it_started(
    monkeypatch, tmp_path
):
    """The viewer that asked for the spawn is gone before it lands: the
    child is still the shell's, and shutdown ends it."""
    calls: list = []
    _slow_spawn(monkeypatch, calls)

    async def run():
        shell = clipty.ShellPty(argv=REPL, cwd=str(tmp_path))
        task = asyncio.ensure_future(shell.start_once())
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await shell.shutdown()   # waits for the spawn in flight
        pid = shell.pid
        return pid, shell.exited

    pid, exited = asyncio.run(run())
    assert pid is not None, "the spawn the cancelled viewer started was lost"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)
        pytest.fail("shutdown left the child the cancelled viewer started")


# --------------------------------------------------------------------------- #
# the spawn itself (pty_backend)
# --------------------------------------------------------------------------- #
def _stat(pid: int) -> tuple:
    with open(f"/proc/{pid}/stat") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    # state ppid pgrp session tty_nr ...
    return int(fields[2]), int(fields[3]), int(fields[4])


@pytest.fixture
def fresh_probe():
    probe = pty_backend._setsid_ctty
    probe.cache_clear()
    yield
    probe.cache_clear()


def _spawn_sleeper(tmp_path):
    return pty_backend.spawn_local(
        ["sh", "-c", "sleep 300 & wait"],
        env=dict(os.environ), cwd=str(tmp_path), cols=80, rows=24,
    )


def _await_gone(pids, timeout=5.0) -> set:
    deadline = time.monotonic() + timeout
    alive = set(pids)
    while alive and time.monotonic() < deadline:
        for pid in list(alive):
            try:
                with open(f"/proc/{pid}/stat") as f:
                    zombie = f.read().rsplit(")", 1)[1].split()[0] == "Z"
            except OSError:
                zombie = True   # gone
            if zombie:   # dead; only its parent's wait is left
                alive.discard(pid)
        time.sleep(0.05)
    for pid in alive:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return alive


def _members(sid: int) -> set:
    out = set()
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                if os.getsid(int(entry)) == sid:
                    out.add(int(entry))
            except OSError:
                pass
    return out


@pytest.mark.parametrize("ctty", ["setsid", "preexec"])
def test_the_child_leads_a_session_on_its_pty_and_a_hangup_ends_the_group(
    ctty, fresh_probe, monkeypatch, tmp_path
):
    """Either way of spawning gives the same child: it is the pid Popen
    returned, leads its own session and group with the PTY as controlling
    terminal, the terminal's hangup (the master closing) ends it, and a
    SIGTERM to its group ends what it started too."""
    if ctty == "setsid":
        if pty_backend._setsid_ctty() is None:
            pytest.skip("no setsid with -c here")
    else:
        monkeypatch.setattr(pty_backend, "_setsid_ctty", lambda: None)

    pty = _spawn_sleeper(tmp_path)
    pid = pty.pid
    deadline = time.monotonic() + 5
    while len(_members(pid)) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    pgrp, session, tty_nr = _stat(pid)
    assert (pgrp, session) == (pid, pid)
    assert tty_nr != 0, "the PTY is not the child's controlling terminal"
    members = _members(pid)
    assert len(members) >= 2, members
    pty.close()   # the terminal hangs up: SIGHUP to its controlling process
    assert pty.reap(5.0) == -signal.SIGHUP
    # (``sh`` does not pass the hangup on to its background job; bash's
    # interactive shell does -- test_clipty_shutdown_hangup.)
    _await_gone(members - {pid}, timeout=0)

    pty = _spawn_sleeper(tmp_path)
    pid = pty.pid
    deadline = time.monotonic() + 5
    while len(_members(pid)) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    members = _members(pid)
    os.killpg(pid, signal.SIGTERM)
    left = _await_gone(members)
    pty.close()
    pty.reap(1.0)
    assert not left, f"SIGTERM to the group left {sorted(left)} running"


def test_the_spawn_does_not_take_a_preexec_hook_when_setsid_can(
    fresh_probe, monkeypatch, tmp_path
):
    """With ``setsid -c`` available nothing runs between fork and exec, so
    CPython keeps its vfork path (the 380 ms -> 0.3 ms of claunch-lrt95.17)."""
    if pty_backend._setsid_ctty() is None:
        pytest.skip("no setsid with -c here")
    seen = {}
    real = subprocess.Popen

    def popen(args, **kw):
        seen.update(kw, args=args)
        return real(args, **kw)

    monkeypatch.setattr(subprocess, "Popen", popen)
    pty = pty_backend.spawn_local(
        ["true"], env=dict(os.environ), cwd=str(tmp_path), cols=80, rows=24
    )
    pty.reap(2.0)
    pty.close()
    assert seen["preexec_fn"] is None
    assert seen["args"][1:] == ["-c", "true"]


def test_a_setsid_without_ctty_support_keeps_the_hook_and_is_asked_once(
    fresh_probe, monkeypatch, tmp_path
):
    """A ``setsid`` that refuses ``-c`` (busybox-style builds without it) is
    judged by what it does, not by being on PATH: the spawn keeps its
    ``preexec_fn``, and the binary is probed once."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "setsid"
    log = tmp_path / "probes"
    fake.write_text(f'#!/bin/sh\necho x >> "{log}"\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    assert pty_backend._setsid_ctty() is None
    seen = {}
    real = subprocess.Popen

    def popen(args, **kw):
        seen.update(kw, args=args)
        return real(args, **kw)

    monkeypatch.setattr(subprocess, "Popen", popen)
    for _ in range(2):
        pty = pty_backend.spawn_local(
            ["true"], env=dict(os.environ), cwd=str(tmp_path), cols=80, rows=24
        )
        pty.reap(2.0)
        pty.close()
    assert seen["preexec_fn"] is not None
    assert seen["args"] == ["true"]
    assert log.read_text().count("x") == 1


def test_a_missing_program_is_still_a_spawn_error(fresh_probe, tmp_path):
    with pytest.raises(pty_backend.PtyError):
        pty_backend.spawn_local(
            ["no-such-program-lrt95-17"], env=dict(os.environ),
            cwd=str(tmp_path), cols=80, rows=24,
        )


def test_the_child_owns_its_session_the_moment_the_spawn_returns(
    fresh_probe, tmp_path
):
    """``Popen`` returns when ``setsid`` is exec'd, before its setsid() and
    TIOCSCTTY: a spawn that returned then left a child in the daemon's own
    session and group, and a ``killpg`` meant for it (``resize``, a test's
    cleanup) reached the daemon. The spawn returns only once the PTY is the
    child's terminal."""
    if pty_backend._setsid_ctty() is None:
        pytest.skip("no setsid with -c here")
    for _ in range(30):
        pty = pty_backend.spawn_local(
            ["sleep", "5"], env=dict(os.environ), cwd=str(tmp_path),
            cols=80, rows=24,
        )
        try:
            assert os.getsid(pty.pid) == pty.pid
            assert os.getpgid(pty.pid) == pty.pid
            assert os.tcgetpgrp(pty._master) == pty.pid  # noqa: SLF001
        finally:
            pty.terminate(force=True)
            pty.reap(2.0)
            pty.close()


def _needs_setsid():
    if pty_backend._setsid_ctty() is None:
        pytest.skip("no setsid with -c here")


def test_a_setsid_that_fails_before_the_terminal_returns_without_waiting_out_the_limit(
    fresh_probe, tmp_path, monkeypatch
):
    """``setsid -c`` that exits before its TIOCSCTTY (here: exits 3 at once)
    never makes the PTY anyone's terminal. The spawn must notice the exit and
    return, not hold the thread for the whole limit, and the code it reports
    is the one the child exited with."""
    fake = tmp_path / "setsid"
    fake.write_text("#!/bin/sh\nexit 3\n")
    fake.chmod(0o755)
    monkeypatch.setattr(pty_backend, "_setsid_ctty", lambda: str(fake))
    monkeypatch.setattr(pty_backend, "CTTY_TIMEOUT", 5.0)
    started = time.monotonic()
    pty = pty_backend.spawn_local(
        ["sleep", "30"], env=dict(os.environ), cwd=str(tmp_path),
        cols=80, rows=24,
    )
    took = time.monotonic() - started
    try:
        assert pty.reap(2.0) == 3
    finally:
        pty.close()
    assert took < 1.0, f"the spawn waited {took:.2f}s for a child that had exited"


def test_a_child_that_never_takes_its_terminal_is_killed_and_the_spawn_fails(
    fresh_probe, tmp_path, monkeypatch
):
    """Past the limit the spawn kills the child and raises, so no caller holds
    a child that still sits in the daemon's own process group."""
    _needs_setsid()
    monkeypatch.setattr(pty_backend, "CTTY_TIMEOUT", 0.2)
    spawned = []
    real_popen = subprocess.Popen

    def recording(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(pty_backend.subprocess, "Popen", recording)
    monkeypatch.setattr(pty_backend.os, "tcgetpgrp", lambda fd: -1)
    with pytest.raises(pty_backend.PtyError, match="no controlling terminal"):
        pty_backend.spawn_local(
            ["sleep", "30"], env=dict(os.environ), cwd=str(tmp_path),
            cols=80, rows=24,
        )
    assert len(spawned) == 1
    assert spawned[0].poll() is not None, "the child outlived the failed spawn"


def test_resize_never_signals_the_daemons_own_process_group(
    fresh_probe, tmp_path, monkeypatch
):
    """``resize`` puts SIGWINCH on the child's group; a child found in the
    daemon's group gets the new size and no signal."""
    pty = pty_backend.spawn_local(
        ["sleep", "5"], env=dict(os.environ), cwd=str(tmp_path),
        cols=80, rows=24,
    )
    sent = []
    try:
        monkeypatch.setattr(pty_backend.os, "killpg", lambda g, s: sent.append(g))
        pty.resize(100, 30)
        assert sent == [pty.pid]
        monkeypatch.setattr(pty_backend.os, "getpgid", lambda pid: os.getpgrp())
        pty.resize(120, 40)
        assert sent == [pty.pid]
    finally:
        monkeypatch.undo()
        pty.terminate(force=True)
        pty.reap(2.0)
        pty.close()


# where a relative argv[0] is looked for (claunch-lrt95.22)
# --------------------------------------------------------------------------- #
def _program(where, code: int):
    where.mkdir(parents=True, exist_ok=True)
    path = where / "prog"
    path.write_text(f"#!/bin/sh\nexit {code}\n")
    path.chmod(0o755)
    return path


def _exit_code_of(argv, cwd) -> int:
    pty = pty_backend.spawn_local(
        argv, env=dict(os.environ), cwd=cwd, cols=80, rows=24,
    )
    try:
        return pty.reap(5.0)
    finally:
        pty.close()


def test_a_relative_program_is_found_in_the_childs_directory(
    fresh_probe, tmp_path, monkeypatch
):
    """The exec resolves ``./bin/prog`` against the child's ``cwd``; the check
    before it must look there too, not in the daemon's own directory."""
    _needs_setsid()
    child, daemon = tmp_path / "child", tmp_path / "daemon"
    _program(child / "bin", 7)
    daemon.mkdir()
    monkeypatch.chdir(daemon)
    assert _exit_code_of(["./bin/prog"], str(child)) == 7


def test_a_relative_program_only_in_the_daemons_directory_is_not_found(
    fresh_probe, tmp_path, monkeypatch
):
    _needs_setsid()
    child, daemon = tmp_path / "child", tmp_path / "daemon"
    child.mkdir()
    _program(daemon / "bin", 7)
    monkeypatch.chdir(daemon)
    with pytest.raises(pty_backend.PtyError, match="not found"):
        _exit_code_of(["./bin/prog"], str(child))


def test_without_a_cwd_a_relative_program_is_found_where_the_daemon_runs(
    fresh_probe, tmp_path, monkeypatch
):
    """``cwd=None`` leaves the child in the daemon's directory, which is
    where the exec looks, so the check looks there as well."""
    _needs_setsid()
    _program(tmp_path / "bin", 5)
    monkeypatch.chdir(tmp_path)
    assert _exit_code_of(["./bin/prog"], None) == 5


def test_an_absolute_program_is_found_whatever_the_childs_directory(
    fresh_probe, tmp_path
):
    _needs_setsid()
    prog = _program(tmp_path / "elsewhere", 6)
    (tmp_path / "child").mkdir()
    assert _exit_code_of([str(prog)], str(tmp_path / "child")) == 6
