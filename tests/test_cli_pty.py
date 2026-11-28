"""The dashboard's CLI tab: one raw, unmanaged shell over its own WebSocket.

Sessions are managed agents; this is neither — no name, no harness, no
restore, just a persistent shell on the daemon machine. The tests drive the
``/api/cli/ws`` endpoint against a real PTY child (an interactive Python
REPL, ``python -i``) through the daemon app, so the protocol is exercised
both ways against a genuine console.

The REPL is the sync point, but the *output line*, not the prompt, is what
tests wait on after typing: ConPTY makes readline re-render its prompt line
after each echoed keystroke, so ">>> " is on the wire mid-typing, before
the line has been processed — waiting for it would pass on a redraw. An
expression's printed result (``42``) cannot appear before the line is
executed, so the result is the wait; the prompt is only waited on when
nothing has been typed yet.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time

import pytest
from aiohttp import WSMsgType, test_utils

from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.clipty import ShellPty, _config_argv, default_shell_argv
from claude_launcher.daemon.manager import SessionManager

# A quiet interactive REPL: -q drops the banner, -u flushes output eagerly,
# so ">>> " appears as soon as the child is ready to take input.
REPL = [sys.executable, "-i", "-u", "-q"]

BEARER = {"Authorization": "Bearer sekrit"}


async def _next_json(sock, timeout=30.0):
    """The next text frame, parsed — passing over any binary frames in the
    way. The two lanes are mixed on this socket (raw shell output — cursor
    redraws, terminal queries — interleaves with control frames), so "the
    next control message" has to skip whatever data is in front of it."""
    while True:
        msg = await asyncio.wait_for(sock.receive(), timeout)
        if msg.type == WSMsgType.BINARY:
            continue
        assert msg.type == WSMsgType.TEXT, f"expected a text frame, got {msg.type}"
        return json.loads(msg.data)


async def _stream_until(sock, needle: bytes, timeout=30.0):
    """Accumulate binary output until ``needle`` is inside it.

    Text frames (init, exit, ...) are skipped — callers that need them read
    them before waiting on output. Returns everything seen.
    """
    buf = bytearray()
    while needle not in buf:
        msg = await asyncio.wait_for(sock.receive(), timeout)
        if msg.type == WSMsgType.BINARY:
            buf += msg.data
    return bytes(buf)


async def _swallow(sock, seconds: float):
    """No *control* frame should arrive for a moment. Stray binary output
    is passed over — the point is that keystrokes stop reaching the shell,
    not that the pty goes byte-silent."""
    while True:
        try:
            msg = await asyncio.wait_for(sock.receive(), seconds)
        except asyncio.TimeoutError:
            return  # quiet: nothing at all arrived
        if msg.type == WSMsgType.BINARY:
            continue  # data noise; keep listening
        raise AssertionError(f"expected silence, got a {msg.type} frame")


def test_default_shell_argv():
    argv = default_shell_argv()
    assert argv and isinstance(argv[0], str) and argv[0]
    assert _config_argv(None) is None
    assert _config_argv("powershell") == ["powershell"]
    assert _config_argv(["pwsh", "-NoLogo"]) == ["pwsh", "-NoLogo"]


def test_cli_shell_does_not_inherit_the_daemons_no_colour_answers(
    home, monkeypatch, tmp_path
):
    """The CLI tab is a terminal too, so the daemon's inherited ``NO_COLOR`` /
    ``TERM=dumb`` must not follow the shell in."""
    from claude_launcher.daemon import clipty, pty_backend

    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("TERM", "dumb")
    seen = {}

    class _Fake:
        pid = 1

        def read(self):
            return b""

        def terminate(self, force=False):
            pass

        def close(self):
            pass

    def fake_spawn(argv, *, env, cwd, cols, rows):
        seen.update(env)
        return _Fake()

    monkeypatch.setattr(pty_backend, "spawn_local", fake_spawn)

    async def run():
        shell = clipty.ShellPty(argv=REPL, cwd=str(tmp_path))
        assert shell.restart()

    asyncio.run(run())

    assert "NO_COLOR" not in seen
    assert seen.get("TERM") != "dumb"


def test_the_cli_shell_is_marked_so_a_restart_can_leave_it(
    home, monkeypatch, tmp_path
):
    """The tab's shell dies with the daemon, and so does anything it starts in
    its process group. The marker is what lets a restart typed here hand
    itself to a detached process instead of dying between stop and start
    (claunch-k9fpi)."""
    from claude_launcher.daemon import clipty, pty_backend

    seen = {}

    class _Fake:
        pid = 1

        def read(self):
            return b""

        def terminate(self, force=False):
            pass

        def close(self):
            pass

    def fake_spawn(argv, *, env, cwd, cols, rows):
        seen.update(env)
        return _Fake()

    monkeypatch.setattr(pty_backend, "spawn_local", fake_spawn)
    monkeypatch.delenv(clipty.CLI_TAB_ENV, raising=False)

    async def run():
        shell = clipty.ShellPty(argv=REPL, cwd=str(tmp_path))
        assert shell.restart()

    asyncio.run(run())

    assert seen.get(clipty.CLI_TAB_ENV) == "1"
    assert clipty.CLI_TAB_ENV == "CLAUNCH_CLI_TAB"


def test_the_cli_shell_does_not_inherit_the_daemons_interpreter_settings(
    home, monkeypatch, tmp_path
):
    """A ``claunch`` typed into this tab is the one from the ordinary tool
    venv, and it cannot start with ``PYTHON_GIL=0`` in its environment --
    CPython refuses the setting in preinit, before our code runs
    (claunch-t9xko). The shell's environment must not carry it.
    """
    from claude_launcher.daemon import clipty, pty_backend

    seen = {}

    class _Fake:
        pid = 1

        def read(self):
            return b""

        def terminate(self, force=False):
            pass

        def close(self):
            pass

    def fake_spawn(argv, *, env, cwd, cols, rows):
        seen.update(env)
        return _Fake()

    monkeypatch.setattr(pty_backend, "spawn_local", fake_spawn)
    monkeypatch.setenv("PYTHON_GIL", "0")

    async def run():
        shell = clipty.ShellPty(argv=REPL, cwd=str(tmp_path))
        assert shell.restart()

    asyncio.run(run())

    assert "PYTHON_GIL" not in seen


def _spawn_env_capture(monkeypatch):
    """``pty_backend.spawn_local`` replaced by a capture: returns the env
    dict the shell's child was handed."""
    from claude_launcher.daemon import pty_backend

    seen = {}

    class _Fake:
        pid = 1

        def read(self):
            return b""

        def terminate(self, force=False):
            pass

        def close(self):
            pass

    def fake_spawn(argv, *, env, cwd, cols, rows):
        seen.update(env)
        return _Fake()

    monkeypatch.setattr(pty_backend, "spawn_local", fake_spawn)
    return seen


def test_session_shell_applies_the_templates_common_env(home, monkeypatch, tmp_path):
    """The pane is where the user runs git by hand, so its shell must see the
    same ``template.env`` the session's harness child gets from
    ``runner.child_env`` — GIT_CONFIG_GLOBAL above all (claunch-ol3w0)."""
    from claude_launcher import store
    from claude_launcher.daemon import clipty

    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    store.set_template_env({"GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig-main")})
    seen = _spawn_env_capture(monkeypatch)

    async def run():
        shell = clipty.SessionShell(argv=REPL, cwd=str(tmp_path))
        assert shell.restart()

    asyncio.run(run())

    assert seen["GIT_CONFIG_GLOBAL"] == str(tmp_path / "gitconfig-main")


def test_the_cli_tab_shell_layers_nothing_over_the_daemons_env(
    home, monkeypatch, tmp_path
):
    """The template env is for sessions; the CLI tab's shell keeps the
    daemon's own environment and nothing more (scope pin)."""
    from claude_launcher import store
    from claude_launcher.daemon import clipty

    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    store.set_template_env({"GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig-main")})
    seen = _spawn_env_capture(monkeypatch)

    async def run():
        shell = clipty.ShellPty(argv=REPL, cwd=str(tmp_path))
        assert shell.restart()

    asyncio.run(run())

    assert "GIT_CONFIG_GLOBAL" not in seen


def test_session_shell_env_lets_git_commit(home, monkeypatch, tmp_path):
    """The acceptance, end to end: git run with exactly the env a
    SessionShell hands its child commits with no identity configured
    anywhere else."""
    from claude_launcher import store
    from claude_launcher.daemon import clipty

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    gitconfig = tmp_path / "gitconfig-main"
    gitconfig.write_text(
        "[user]\n\tname = Session Shell\n\temail = shell@claunch.invalid\n"
    )
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    store.set_template_env({"GIT_CONFIG_GLOBAL": str(gitconfig)})
    seen = _spawn_env_capture(monkeypatch)

    async def run():
        shell = clipty.SessionShell(argv=REPL, cwd=str(tmp_path))
        assert shell.restart()

    asyncio.run(run())

    home_dir = tmp_path / "home-without-gitconfig"
    home_dir.mkdir()
    git_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home_dir),
        "GIT_CONFIG_GLOBAL": seen["GIT_CONFIG_GLOBAL"],
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], env=git_env, cwd=repo, capture_output=True, text=True
        )

    (repo / "file.txt").write_text("x")
    assert git("init", "-q").returncode == 0
    assert git("add", "file.txt").returncode == 0
    commit = git("commit", "-q", "-m", "identity from the template env")
    assert commit.returncode == 0, commit.stderr


#: A session leader that starts one child in its own process group and one in
#: a session of its own, then waits to be killed. The two children write a
#: marker after a delay, so what survives is visible after the leader is gone.
#:
#: Each child sets SIGHUP back to SIG_DFL before doing anything, and reports
#: that it did (its ``.up`` file). An ignored disposition is inherited across
#: fork+exec, so under a runner that started with SIGHUP ignored (``trap ''
#: HUP`` in a parent shell, or any parent that masked it) the ordinary child
#: would survive the leader's death and this test would be measuring the
#: runner, not the kernel — measured: this test failed every run under
#: ``trap '' HUP`` and passed every run without it. The leader writes ``ready``
#: only once both children have reported, so the test never kills it while a
#: child is still booting — a SIGHUP that arrives before the reset is ignored,
#: and a child forked after the group's SIGHUP is sent never receives it.
#:
#: The 10s deadline has to *fail*, not fall through: writing ``ready`` after it
#: expires would put back exactly the hole this handshake closes, silently, on
#: the slow runs where it matters most. A child measured 10.01s to start once
#: in three under load (s1262-rev, claunch-c1yst), so the window is real. When
#: it expires the leader exits without ``ready`` and the test fails at its own
#: message instead — "the leader must start both children before it is killed".
#:
#: How long each child waits between ``.up`` and its marker. The test reads it
#: to know when the attached child *would* have written, so the negative
#: assertion has a deadline instead of a guessed sleep (claunch-cc1j6).
CHILD_MARK_DELAY = 1.2

#: Slack added to that deadline before the negative assertion is read: the
#: child's own ``time.sleep`` overshoots under load, and the assertion must
#: not fire while a live child is still on its way to the marker. Measured
#: over 20 runs at load 29-30 (claunch-cc1j6): the gap between the marker
#: and ``.up`` minus the delay had a median of 0.020 s and a maximum of
#: 0.102 s, so this is about three times the maximum. The files carry
#: nanosecond mtimes (ext4), so ``mtime + delay`` is not rounded to a second.
MARK_MARGIN = 0.3

_LEADER = r"""
import os, subprocess, sys, time
attached, detached, ready = sys.argv[1], sys.argv[2], sys.argv[3]
delay = sys.argv[4]
child = (
    "import signal, sys, time\n"
    "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
    "open(sys.argv[2], 'w').write('x')\n"
    "time.sleep(float(sys.argv[3]))\n"
    "open(sys.argv[1], 'w').write('x')\n"
)
up = [attached + ".up", detached + ".up"]
subprocess.Popen([sys.executable, "-c", child, attached, up[0], delay])
subprocess.Popen([sys.executable, "-c", child, detached, up[1], delay], start_new_session=True)
deadline = time.time() + 10.0
while time.time() < deadline and not all(os.path.exists(p) for p in up):
    time.sleep(0.02)
if not all(os.path.exists(p) for p in up):
    sys.exit("children did not report their SIGHUP reset within 10s")
open(ready, "w").write("x")
time.sleep(30)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX session/process group")
def test_a_child_of_the_tab_shell_dies_with_it_unless_detached(home, tmp_path):
    """The mechanism behind claunch-k9fpi, measured rather than assumed.

    The CLI tab's shell is a session leader; the daemon terminates it as part
    of its own shutdown. When a session leader dies the kernel SIGHUPs its
    foreground process group, so a child that stayed in that group dies too —
    which is how a restart typed into the tab lost its start half. A child
    started in its own session (what ``_hand_off_restart`` does) lives on.

    Two things this test has to control or it measures the wrong subject, both
    measured against this machine (claunch-c1yst):

    - the children's SIGHUP disposition, which is inherited across exec (see
      ``_LEADER``). A runner that ignores SIGHUP makes the ordinary child
      survive, and the failure says "the child outlived the leader" about a
      kernel that was never asked;
    - when the leader is killed. The fixed delay it used to sleep could pass
      before both children were forked under load, and a child created after
      the group's SIGHUP is delivered keeps running — the assertion then
      reads a schedule, not the mechanism.
    """
    from claude_launcher.daemon import pty_backend

    attached = tmp_path / "attached"
    detached = tmp_path / "detached"
    ready = tmp_path / "ready"
    #: The attached child reports it reset SIGHUP before the leader is killed;
    #: its mtime is the start of the clock the negative assertion reads.
    attached_up = attached.parent / (attached.name + ".up")
    pty = pty_backend.spawn_local(
        [sys.executable, "-c", _LEADER, str(attached), str(detached), str(ready),
         str(CHILD_MARK_DELAY)],
        env=dict(os.environ), cwd=str(tmp_path), cols=80, rows=24,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), "the leader must start both children before it is killed"
        pty.terminate(force=False)   # the session leader dies here
        # Each child writes its marker one CHILD_MARK_DELAY after its own
        # ``.up``, and those two files carry the start times: the attached
        # child's own ``.up`` mtime plus the delay is the moment it would
        # have written had it lived, whatever the skew between the two
        # forks. Waiting for that moment -- and for the detached marker, so
        # this also fails when the one child that should survive did not --
        # replaces the fixed 2.5 s (claunch-cc1j6). Poll 20 ms; the cap is
        # 10 s and reaching it fails rather than falling through, or a child
        # that never started would read as a passing test.
        due = os.path.getmtime(attached_up) + CHILD_MARK_DELAY + MARK_MARGIN
        # The deadline starts from a file mtime, which is wall clock, so it
        # is converted to the monotonic clock exactly once, here, and every
        # comparison after that is monotonic. A wall clock that steps
        # forward would otherwise read as "the moment passed" while only
        # part of the delay had run -- and reading the negative assertion
        # too early is the exact window this test guards. A backward step
        # only lengthens the wait either way. The conversion itself is one
        # subtraction, so a step between the two reads below moves the
        # deadline by at most that step, before any waiting starts.
        due_mono = time.monotonic() + (due - time.time())
        deadline = time.monotonic() + 10.0
        while (time.monotonic() < deadline
               and (time.monotonic() < due_mono or not detached.exists())):
            time.sleep(0.02)
        assert detached.exists(), (
            "the detached child wrote no marker within 10 s of the leader's "
            f"death; it writes one {CHILD_MARK_DELAY} s after its .up file"
        )
        assert time.monotonic() >= due_mono, (
            "the attached child's marker was due before the wait ended; the "
            "10 s cap expired first"
        )
    finally:
        pty.close()

    assert not attached.exists(), "an ordinary child dies with the leader"


def test_cli_terminal_roundtrip_and_persistence(home, tmp_path):
    """Typed bytes reach the shell, output streams back, and the shell —
    and its output ring — survive the viewer leaving."""

    async def run():
        shell = ShellPty(argv=REPL, cwd=str(tmp_path))
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), shell=shell)
        client = test_utils.TestClient(test_utils.TestServer(app))
        await client.start_server()
        try:
            ws = await client.ws_connect("/api/cli/ws", headers=BEARER)
            init = await _next_json(ws)
            assert init["type"] == "init"
            assert init["exited"] is False
            assert init["cols"] and init["rows"]

            await _stream_until(ws, b">>>")
            await ws.send_bytes(b"print(41 + 1)\r")
            await _stream_until(ws, b"42\r\n")   # the result, not a prompt redraw
            await ws.send_bytes(b"print(42 + 1)\r")
            await _stream_until(ws, b"43\r\n")
            pid = init["pid"]
            await ws.close()

            # A new viewer: the same shell is still running underneath, and
            # the ring replays what it printed while nobody was watching.
            ws2 = await client.ws_connect("/api/cli/ws", headers=BEARER)
            init2 = await _next_json(ws2)
            assert init2["type"] == "init" and init2["exited"] is False
            assert init2["pid"] == pid  # same child, not a fresh one
            await _stream_until(ws2, b"42\r\n")  # replayed from the ring
            await ws2.send_bytes(b"print(43 + 1)\r")
            await _stream_until(ws2, b"44\r\n")
            await ws2.close()
        finally:
            await client.close()
        assert shell.exited  # the app's shutdown killed the child

    asyncio.run(run())


def test_cli_resize_reaches_every_viewer(home, tmp_path):
    """One viewer's resize control is applied to the pty and announced to
    every other viewer."""

    async def run():
        shell = ShellPty(argv=REPL, cwd=str(tmp_path), cols=80, rows=24)
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), shell=shell)
        client = test_utils.TestClient(test_utils.TestServer(app))
        await client.start_server()
        try:
            ws1 = await client.ws_connect("/api/cli/ws", headers=BEARER)
            await _next_json(ws1)
            ws2 = await client.ws_connect("/api/cli/ws", headers=BEARER)
            init2 = await _next_json(ws2)
            assert (init2["cols"], init2["rows"]) == (80, 24)
            await _stream_until(ws1, b">>>")

            await ws1.send_str(json.dumps({"type": "resize", "cols": 90, "rows": 25}))
            awaited = await _next_json(ws2)
            assert awaited["type"] == "resize"
            assert (awaited["cols"], awaited["rows"]) == (90, 25)
            assert (shell.cols, shell.rows) == (90, 25)
            await ws1.close()
            await ws2.close()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_restart_frame_is_refused_while_the_child_is_live(home, tmp_path):
    """The pane's restart control is for an exited shell. A frame that
    arrives while one is running is answered and dropped, so a client that is
    not the panel cannot kill a shell somebody is using (claunch-742jf.1)."""

    async def run():
        shell = ShellPty(argv=REPL, cwd=str(tmp_path))
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), shell=shell)
        client = test_utils.TestClient(test_utils.TestServer(app))
        await client.start_server()
        try:
            ws = await client.ws_connect("/api/cli/ws", headers=BEARER)
            init = await _next_json(ws)
            await _stream_until(ws, b">>>")

            await ws.send_str(json.dumps({"type": "restart"}))
            refused = await _next_json(ws)
            assert refused["type"] == "restart" and refused["ok"] is False
            assert refused["reason"] == "live"
            assert refused["pid"] == init["pid"] == shell.pid
            assert shell.exited is False

            # The child was left alone: keystrokes still reach it.
            await ws.send_bytes(b"print(7 * 6)\r")
            await _stream_until(ws, b"42\r\n")
            assert shell.pid == init["pid"]
            await ws.close()
        finally:
            await client.close()

    asyncio.run(run())


def test_cli_exit_then_restart(home, tmp_path):
    """An exited shell drops keystrokes and says so; the restart control
    revives it as a fresh child (new pid), while the socket stays up."""

    async def run():
        shell = ShellPty(argv=REPL, cwd=str(tmp_path))
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), shell=shell)
        client = test_utils.TestClient(test_utils.TestServer(app))
        await client.start_server()
        try:
            ws = await client.ws_connect("/api/cli/ws", headers=BEARER)
            init = await _next_json(ws)
            await _stream_until(ws, b">>>")

            await ws.send_bytes(b"exit()\r")
            exit_frame = await _next_json(ws)
            assert exit_frame["type"] == "exit"
            assert shell.exited

            # Keystrokes after exit go nowhere — the daemon drops them and
            # the socket stays open for the restart control.
            await ws.send_bytes(b"print(1)\r")
            await _swallow(ws, 1.5)
            assert shell.exited

            # A viewer attaching to the dead shell is told it is dead:
            # start_once only ever starts a shell that never existed, so an
            # exited shell stays exited until a viewer asks for restart.
            assert shell.start_once() is False
            ws2 = await client.ws_connect("/api/cli/ws", headers=BEARER)
            init2 = await _next_json(ws2)
            assert init2["type"] == "init" and init2["exited"] is True
            await _stream_until(ws2, b">>>")   # the ring still replays
            await ws2.close()
            # (a brand-new daemon incarnation would start one fresh)
            shell2 = ShellPty(argv=REPL, cwd=str(tmp_path))
            assert shell2.start_once() is True
            assert not shell2.exited
            await shell2.shutdown()

            # The restart control brings a fresh child up under the same
            # socket, announced with a new pid.
            await ws.send_str(json.dumps({"type": "restart"}))
            revived = await _next_json(ws)
            assert revived["type"] == "init" and revived["exited"] is False
            assert revived["pid"] != init["pid"]
            await _stream_until(ws, b">>>")
            await ws.send_bytes(b"print(2 + 2)\r")
            await _stream_until(ws, b"4\r\n")
            await ws.close()
        finally:
            await client.close()

    asyncio.run(run())


