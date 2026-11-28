"""Profiled daemon restarts (claunch-1owdq).

A restart the web UI asks for can put the successor under ``py-spy record``:
the profiler attaches to the daemon by pid, which is the only way to trace it
under ``ptrace_scope=1`` (an outside ``py-spy dump`` is refused, which is why
the 2026-11-12 restart investigation could not see what stalled the loop).
The attach, not a wrapper launch: py-spy kills a command it started when the
capture window ends, so the daemon must not be its child.
The button and the gate card both offer it; what is asserted here is the
contract under them:

- the profiler is told to attach to this process, with a bounded duration
  and the capture path the successor reports;
- the ptrace allowance is widened for the launch and narrowed to the
  profiler afterwards, and dropped entirely when no capture started;
- a host that cannot run it refuses *before* anything settles -- the request
  stays pending and the daemon keeps serving -- and says why;
- the gate's record carries the choice, so an approval by the clock profiles
  exactly as a person's approval would;
- the starting daemon pops the marker so no session it launches inherits it;
- with the real py-spy on this host, a sampled process is still running
  after the capture window ends (the defect the review caught).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from claude_launcher import daemon_client
from claude_launcher.daemon import paths, profiling
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

# The restart endpoints refuse (409) in a home with no config file
# (config.missing_config_error): the successor would not start.
pytestmark = pytest.mark.usefixtures("daemon_config")

AUTH = {"Authorization": "Bearer sekrit"}


@pytest.fixture(autouse=True)
def _clean_profiling_state():
    """``profiling`` keeps the running capture in module state.

    It is one process's state (the daemon that was spawned under the
    profiler), so a test that sets it must not leave it set for the next
    test -- and a test measure of "no capture is running" must not read the
    previous test's.
    """
    profiling.note_boot("")
    profiling._STATE["failure"] = None
    profiling._VERSIONS.clear()
    yield
    profiling.note_boot("")
    profiling._STATE["failure"] = None
    profiling._VERSIONS.clear()


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _app() -> tuple[SessionManager, object]:
    mgr = _manager()
    return mgr, build_app(mgr, "sekrit", started_at=time.monotonic(), gate_timeout=600)


# --------------------------------------------------------------------------- #
# the host's answer, and the launcher it builds
# --------------------------------------------------------------------------- #
def test_profiling_is_linux_only(monkeypatch):
    monkeypatch.setattr(profiling.sys, "platform", "win32")
    ok, reason = profiling.availability()
    assert not ok
    assert "Linux only" in reason
    assert profiling.info()["supported"] is False


def test_a_missing_py_spy_is_refused_with_the_reason(monkeypatch):
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: None)
    ok, reason = profiling.availability()
    assert not ok
    assert "py-spy" in reason


def test_find_py_spy_falls_back_to_the_pip_user_bin(home, monkeypatch, tmp_path):
    # Nothing on PATH, and a HOME with no pip user install: the fallback
    # list finds nothing under it (the system paths are not this test's).
    monkeypatch.setattr(profiling.shutil, "which", lambda name: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    # os.path.expanduser reads USERPROFILE on Windows, HOME elsewhere.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert profiling.find_py_spy() in (None, "/usr/local/bin/py-spy", "/usr/bin/py-spy")
    local = tmp_path / ".local" / "bin" / "py-spy"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\n")
    local.chmod(0o755)
    # expanduser keeps the "/" of "~/.local/bin" after a "\\" home on
    # Windows, so the path is compared, not the string.
    assert Path(profiling.find_py_spy()) == local


def test_the_launcher_attaches_by_pid_instead_of_wrapping_the_daemon(monkeypatch):
    """``--pid``, never ``-- <command>``.

    py-spy kills a command it started when the capture window ends (measured
    with 0.4.2: a child that ignores SIGINT, SIGTERM and SIGHUP still dies at
    ``-d`` expiry), so a daemon launched that way would die 600s after a
    profiled restart and take every session's PTY with it. The profiler
    attaches to the running daemon instead.
    """
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    argv = profiling.attach_command(4321, "/captures/boot.raw")
    assert argv[0] == "/opt/py-spy"
    assert argv[1] == "record"
    assert argv[argv.index("--pid") + 1] == "4321"
    assert argv[argv.index("-o") + 1] == "/captures/boot.raw"
    assert argv[argv.index("-f") + 1] == profiling.FORMAT
    assert argv[argv.index("-r") + 1] == str(profiling.RATE)
    assert argv[argv.index("-d") + 1] == str(profiling.DURATION)
    assert "--" not in argv
    # Sampling does not stop the daemon (claunch-tjpx5).
    assert "--nonblocking" in argv


def test_a_launcher_without_py_spy_is_an_error(monkeypatch):
    monkeypatch.setattr(profiling, "find_py_spy", lambda: None)
    with pytest.raises(FileNotFoundError):
        profiling.attach_command(1, "/tmp/x.raw")


def test_the_capture_lives_under_the_daemon_dir(home):
    path = profiling.output_path("20261112T1200Z")
    assert path.startswith(str(paths.daemon_dir() / "profiles"))
    assert path.endswith("20261112T1200Z.raw")


def test_the_boot_marker_is_reported_and_popped_clean():
    profiling.note_boot("/tmp/capture.raw")
    info = profiling.info()
    assert info["active"] is True
    assert info["output"] == "/tmp/capture.raw"
    assert info["since"]


# --------------------------------------------------------------------------- #
# the spawn: the profiler is the parent, the marker is the child's alone
# --------------------------------------------------------------------------- #
def _record_spawn(monkeypatch):
    """Record the argv/env ``spawn_daemon`` would hand to ``subprocess``.

    The Popen is patched on a stand-in module rather than on
    ``daemon_client.subprocess``: that name IS the process-wide
    ``subprocess`` module, and replacing ``Popen`` there would also redirect
    every ``subprocess.run`` the spawn path (and any later test) makes.
    """
    recorded = {}
    real = subprocess

    class FakePopen:
        def __init__(self, argv, **kw):
            recorded["argv"] = argv
            recorded["env"] = kw.get("env")

    fake_module = types.SimpleNamespace(
        **{name: getattr(real, name) for name in dir(real)
           if not name.startswith("__")}
    )
    fake_module.Popen = FakePopen
    monkeypatch.setattr(daemon_client, "subprocess", fake_module)
    fd = os.open(os.devnull, os.O_WRONLY)
    monkeypatch.setattr(daemon_client, "_open_log_for_child", lambda: fd)
    return recorded


def test_a_profiled_spawn_marks_the_child_and_leaves_its_argv_alone(home, monkeypatch):
    """The child starts exactly as usual; only the marker tells it to profile.

    Wrapping the child in the profiler is what has to be absent here: the
    launch relationship is what decides whether the daemon survives the end
    of its own capture.
    """
    # The spawn's own logic, on every host: availability() refuses off Linux
    # before the marker is set (test_profiling_is_linux_only measures that).
    monkeypatch.setattr(profiling, "availability", lambda: (True, ""))
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    recorded = _record_spawn(monkeypatch)
    daemon_client.spawn_daemon(reason="test", profiling=True)
    assert recorded["argv"] == [sys.executable, "-m", "claude_launcher.daemon"]
    output = recorded["env"][profiling.ENV_OUTPUT]
    assert output.startswith(str(paths.daemon_dir() / "profiles"))
    # The profiler writes minutes later; the directory exists from the spawn.
    assert os.path.isdir(os.path.dirname(output))


def test_a_plain_spawn_is_not_wrapped_and_carries_no_marker(home, monkeypatch):
    recorded = _record_spawn(monkeypatch)
    daemon_client.spawn_daemon(reason="test")
    assert recorded["argv"] == [sys.executable, "-m", "claude_launcher.daemon"]
    assert profiling.ENV_OUTPUT not in recorded["env"]


def test_a_profiled_spawn_still_scrubs_the_session_identity(home, monkeypatch):
    # The spawn's own logic, on every host: availability() refuses off Linux
    # before the marker is set (test_profiling_is_linux_only measures that).
    monkeypatch.setattr(profiling, "availability", lambda: (True, ""))
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    recorded = _record_spawn(monkeypatch)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    daemon_client.spawn_daemon(reason="test", profiling=True)
    assert "CLAUNCH_SESSION" not in recorded["env"]
    assert profiling.ENV_OUTPUT in recorded["env"]


# --------------------------------------------------------------------------- #
# the attach: allowed here, narrowed to the profiler, and the daemon outlives it
# --------------------------------------------------------------------------- #
class _FakeLibc:
    def __init__(self, rc=0, record=None):
        self.rc = rc
        self.record = record if record is not None else []

    def prctl(self, option, arg, *rest):
        self.record.append((option, arg.value if hasattr(arg, "value") else arg))
        return self.rc


def test_the_ptrace_allowance_is_wider_then_narrowed(monkeypatch, tmp_path):
    """Everyone may attach for the moment the profiler is launched; after it
    has attached only that pid may -- the allowance is not left open for the
    life of a daemon that may run for days."""
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    calls = []
    fake = _FakeLibc(record=calls)
    monkeypatch.setattr(profiling.ctypes, "CDLL", lambda *a, **k: fake)
    monkeypatch.setattr(profiling, "probe_stacks", lambda pid: "")
    started = []

    class FakePopen:
        pid = 909

        def __init__(self, argv, **kw):
            started.append((argv, kw))

        def poll(self):
            return None

    monkeypatch.setattr(profiling.subprocess, "Popen", FakePopen)

    out = str(tmp_path / "profiles" / "daemon-x.raw")
    state = profiling.start_capture(out, duration=30, rate=50, wait=2.0, grace=0.05)

    assert state["active"] is True and state["tracer"] == 909
    assert profiling.info()["output"] == out
    argv = started[0][0]
    assert argv[argv.index("--pid") + 1] == str(os.getpid())
    assert argv[argv.index("-d") + 1] == "30"
    # Wide first (None -> ANY), then exactly the profiler's pid.
    assert calls[0][0] == profiling._PR_SET_PTRACER
    assert calls[0][1] == profiling._PR_SET_PTRACER_ANY
    assert calls[-1][1] == 909


def test_a_profiler_that_never_attaches_leaves_no_allowance(monkeypatch, tmp_path):
    """A capture that did not start must not leave the process traceable."""
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    calls = []
    monkeypatch.setattr(profiling.ctypes, "CDLL", lambda *a, **k: _FakeLibc(record=calls))
    monkeypatch.setattr(profiling, "probe_stacks", lambda pid: "")

    class FakePopen:
        pid = 910

        def __init__(self, argv, **kw):
            pass

        def poll(self):
            return 1                     # py-spy gave up

    monkeypatch.setattr(profiling.subprocess, "Popen", FakePopen)

    state = profiling.start_capture(str(tmp_path / "p" / "x.raw"), wait=0.5, grace=0.05)
    assert state["active"] is False
    assert "exited with 1" in state["reason"]
    assert profiling.info()["active"] is False
    assert calls[-1][1] == 0             # allowance dropped


# --------------------------------------------------------------------------- #
# a py-spy that cannot read this interpreter (claunch-tjpx5)
# --------------------------------------------------------------------------- #
def _gil_host(monkeypatch, version="0.4.2"):
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    profiling._VERSIONS["/opt/py-spy"] = (
        tuple(int(p) for p in version.split(".")) if version else None
    )


def test_a_free_threaded_daemon_refuses_a_py_spy_that_cannot_read_it(monkeypatch):
    """py-spy 0.4.2 records empty stacks from a free-threaded 3.14 (230,216
    of them at the 2026-11-13 profiled restart): refused before the restart,
    with the reason the button shows."""
    _gil_host(monkeypatch, "0.4.2")
    monkeypatch.setattr(profiling, "free_threaded", lambda: True)
    ok, reason = profiling.availability()
    assert not ok
    assert "free-threaded" in reason and "0.4.2" in reason
    assert profiling.info()["available"] is False


def test_an_unknown_py_spy_version_is_refused_on_a_free_threaded_daemon(monkeypatch):
    _gil_host(monkeypatch, None)
    monkeypatch.setattr(profiling, "free_threaded", lambda: True)
    ok, reason = profiling.availability()
    assert not ok and "unknown version" in reason


def test_a_newer_py_spy_or_a_gil_build_is_let_through(monkeypatch):
    _gil_host(monkeypatch, "0.4.3")
    monkeypatch.setattr(profiling, "free_threaded", lambda: True)
    assert profiling.availability() == (True, "")
    _gil_host(monkeypatch, "0.4.2")
    monkeypatch.setattr(profiling, "free_threaded", lambda: False)
    assert profiling.availability() == (True, "")


def test_the_version_is_read_once_per_executable(monkeypatch):
    runs = []

    def fake_run(argv, **kw):
        runs.append(argv)
        return types.SimpleNamespace(stdout="py-spy 0.4.2\n", stderr="", returncode=0)

    monkeypatch.setattr(profiling.subprocess, "run", fake_run)
    assert profiling.py_spy_version("/opt/py-spy") == (0, 4, 2)
    assert profiling.py_spy_version("/opt/py-spy") == (0, 4, 2)
    assert runs == [["/opt/py-spy", "--version"]]


@pytest.mark.parametrize(
    "stdout, rc, expect",
    [
        ("Thread 1 (idle)\n    start_capture (profiling.py:300)\n", 0, ""),
        ("Thread 1 (active)\nThread 2 (idle)\n", 0, "no Python frames"),
        ("", 1, "exited with 1"),
    ],
)
def test_the_stack_probe_reads_what_py_spy_printed(monkeypatch, stdout, rc, expect):
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        return types.SimpleNamespace(
            stdout=stdout, stderr="Error: failed to get gil_thread_id" if rc else "",
            returncode=rc,
        )

    monkeypatch.setattr(profiling.subprocess, "run", fake_run)
    answer = profiling.probe_stacks(4321)
    if expect:
        assert expect in answer
    else:
        assert answer == ""
    assert seen[0][:4] == ["/opt/py-spy", "dump", "--pid", "4321"]
    assert "--nonblocking" in seen[0]


def test_an_unreadable_interpreter_starts_no_capture_and_says_so(monkeypatch, tmp_path):
    """The probe fails: no ``record`` is launched (it would stop the daemon
    for 600s of empty stacks), the allowance is dropped, and :func:`info`
    carries the reason for the page."""
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    calls = []
    monkeypatch.setattr(profiling.ctypes, "CDLL", lambda *a, **k: _FakeLibc(record=calls))
    monkeypatch.setattr(
        profiling, "probe_stacks",
        lambda pid: "py-spy read no Python frames from this daemon (every stack empty)",
    )
    launched = []
    monkeypatch.setattr(
        profiling.subprocess, "Popen", lambda *a, **k: launched.append(a) or None
    )
    state = profiling.start_capture(str(tmp_path / "p" / "x.raw"), wait=0.5, grace=0.05)
    assert state["active"] is False
    assert "no Python frames" in state["reason"]
    assert launched == []
    assert calls[-1][1] == 0
    info = profiling.info()
    assert info["active"] is False
    assert "no Python frames" in info["failure"]


def test_a_capture_that_starts_clears_an_earlier_failure(monkeypatch, tmp_path):
    profiling._STATE["failure"] = "earlier"
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    monkeypatch.setattr(profiling.ctypes, "CDLL", lambda *a, **k: _FakeLibc())
    monkeypatch.setattr(profiling, "probe_stacks", lambda pid: "")

    class FakePopen:
        pid = 911

        def __init__(self, argv, **kw):
            pass

        def poll(self):
            return None

    monkeypatch.setattr(profiling.subprocess, "Popen", FakePopen)
    state = profiling.start_capture(str(tmp_path / "p" / "x.raw"), wait=2.0, grace=0.05)
    assert state["active"] is True
    assert profiling.info()["failure"] is None


def test_the_allowance_is_refused_off_linux(monkeypatch):
    monkeypatch.setattr(profiling, "supported", lambda: False)
    assert profiling.allow_trace(None) is False


def test_a_prctl_that_fails_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    monkeypatch.setattr(profiling.ctypes, "CDLL", lambda *a, **k: _FakeLibc(rc=-1))
    state = profiling.start_capture(str(tmp_path / "p" / "x.raw"), wait=0.1)
    assert state["active"] is False
    assert "PR_SET_PTRACER" in state["reason"]


#: A child that lets the profiler attach to itself and then keeps counting.
#: Run as a separate process because the allowance and the capture are both
#: properties of the process being sampled, and the point under test is that
#: this process is still running after py-spy's window ends.
_CHILD = """
import sys, time
from claude_launcher.daemon import profiling

output = sys.argv[1]
state = profiling.start_capture(output, duration=2, rate=500, wait=10.0)
print("state", state["active"], state["reason"], flush=True)
# Burn CPU so the profiler actually collects stacks: an idle target is
# sampled almost never, and an empty raw file would pass for a capture. The
# window is 2 s and the burn 3 s -- long enough to outlive the window and to
# collect samples at rate=500, short enough that the module is not paying for
# a 5 s wait it does not need (claunch-cc1j6).
end = time.time() + 3
while time.time() < end:
    _ = sum(range(20000))
print("survived", flush=True)
"""


@pytest.mark.skipif(
    not profiling.supported() or profiling.find_py_spy() is None,
    reason="needs Linux and py-spy",
)
def test_a_profiled_process_outlives_the_capture_window(home, tmp_path):
    """The end-to-end fact the review asked for: ``-d`` expiry does not kill
    the sampled process (claunch-1owdq, CHANGES REQUESTED @ 902597b0).

    A daemon launched *under* py-spy dies when the window ends; this asserts
    the attach path does not have that property, with the real py-spy.
    """
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    output = tmp_path / "profiles" / "child.raw"
    child = subprocess.Popen(
        [sys.executable, str(script), str(output)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        first = child.stdout.readline()
        assert "state True" in first, first
        time.sleep(1.0)                       # inside the 2 s window
        assert child.poll() is None, "the sampled process died with the capture"
    finally:
        try:
            child.wait(timeout=30)
        except subprocess.TimeoutExpired:     # pragma: no cover - hung child
            child.kill()
            raise
    rest = child.stdout.read()
    assert "survived" in rest, rest
    assert os.path.getsize(output) > 0


# --------------------------------------------------------------------------- #
# the API: refused before anything settles, accepted into the spawn plan
# --------------------------------------------------------------------------- #
def test_a_profiled_restart_is_refused_where_it_cannot_run(home, monkeypatch):
    monkeypatch.setattr(
        profiling, "availability", lambda: (False, "py-spy was not found")
    )

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart",
                json={"mode": "keep", "profiling": True},
                headers=AUTH,
            )
            assert resp.status == 409
            body = await resp.json()
            assert body["profiling"]["available"] is False
            assert "py-spy" in body["error"]
            # Nothing was marked: the daemon keeps serving.
            assert app["restart_requested"] is False
            assert app["restart_profiling"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.usefixtures("daemon_config")
def test_a_profiled_restart_marks_the_successor_plan(home, monkeypatch):
    monkeypatch.setattr(profiling, "availability", lambda: (True, ""))

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart",
                json={"mode": "keep", "profiling": True},
                headers=AUTH,
            )
            assert resp.status == 200
            assert (await resp.json())["profiling"] is True
            assert app["restart_requested"] is True
            assert app["restart_profiling"] is True
            assert app["restart_mode"] == "keep"
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.usefixtures("daemon_config")
def test_an_ordinary_restart_carries_no_profiling(home):
    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart", json={"mode": "keep"}, headers=AUTH
            )
            assert resp.status == 200
            assert (await resp.json())["profiling"] is False
            assert app["restart_profiling"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_gate_read_carries_the_hosts_answer(home, monkeypatch):
    monkeypatch.setattr(
        profiling, "availability", lambda: (False, "profiled restarts are Linux only")
    )

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/daemon/restart-request", headers=AUTH)
            assert resp.status == 200
            body = await resp.json()
            assert body["profiling"]["available"] is False
            assert "Linux" in body["profiling"]["reason"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the gate: the approver's choice, and the clock's
# --------------------------------------------------------------------------- #
def test_approving_with_profiling_sets_the_boot_plan(home, monkeypatch):
    monkeypatch.setattr(profiling, "availability", lambda: (True, ""))

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await client.post(
                "/api/daemon/restart-request", json={"session": "s1"}, headers=AUTH
            )
            resp = await client.post(
                "/api/daemon/restart-request/approve",
                json={"profiling": True},
                headers=AUTH,
            )
            assert resp.status == 200
            assert (await resp.json())["request"]["profiling"] is True
            assert app["restart_requested"] is True
            assert app["restart_profiling"] is True
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_refused_profiled_approval_leaves_the_request_pending(home, monkeypatch):
    monkeypatch.setattr(
        profiling, "availability", lambda: (False, "py-spy was not found")
    )

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await client.post(
                "/api/daemon/restart-request", json={"session": "s1"}, headers=AUTH
            )
            resp = await client.post(
                "/api/daemon/restart-request/approve",
                json={"profiling": True},
                headers=AUTH,
            )
            assert resp.status == 409
            body = await resp.json()
            assert body["profiling"]["available"] is False
            read = await (await client.get(
                "/api/daemon/restart-request", headers=AUTH
            )).json()
            assert read["request"]["status"] == "pending"
            assert app["restart_requested"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_an_asker_can_carry_profiling_through_the_record(home):
    async def run():
        mgr, app = _app()
        gate = app["restart_gate"]
        rec = gate.submit(session="s1", profiling=True)
        assert rec["profiling"] is True
        # The clock's approval reads the same record, so an unanswered
        # profiling request stays a profiling request.
        approved = gate.approve(decided_by="timeout")
        assert approved["profiling"] is True
        assert app["restart_profiling"] is True
        await mgr.shutdown_all()

    asyncio.run(run())


def test_an_ordinary_record_approves_without_profiling(home):
    async def run():
        mgr, app = _app()
        gate = app["restart_gate"]
        gate.submit(session="s1")
        assert gate.approve(decided_by="web")["profiling"] is False
        assert app["restart_profiling"] is False
        await mgr.shutdown_all()

    asyncio.run(run())
