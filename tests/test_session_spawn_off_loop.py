"""The HTTP paths spawn a session's process off the event loop.

Creating the process and its pseudo console took 250-350 ms per session on
this machine, and ``Session.start`` did it on the loop, so every socket and
request stopped for it (claunch-y9ax9.1, found by py-spy on the live daemon).
``launch_async`` and ``respawn_async`` -- what ``api.py`` calls -- run the
spawn on a worker thread; the synchronous ``launch``/``respawn`` stay for the
restore at start-up and the CLI-free callers.

What these pin: the spawn happens on another thread and the loop keeps
turning while it runs, the result is the session ``launch`` would have made,
and a failed spawn leaves the registry the way the synchronous path does.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading

import pytest

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import db, pty_backend, search_records
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager


class _Pty:
    pid = 4242

    def __init__(self):
        self.done = threading.Event()

    def read(self):
        # No deadline: a program is alive until ``terminate`` ends it, and
        # ``b""`` means EOF (pty_backend.Pty.read). A timeout here declared
        # the session dead five seconds after the spawn whatever the test was
        # doing, so ``not revived.exited`` below was a race against the wall
        # clock -- a starved xdist worker that spent 5 s getting from
        # ``respawn_async`` to the assertion failed it (claunch-prcea.1).
        # The reader runs on a daemon thread (session.Session._read_pump), so
        # blocking here holds no process open.
        self.done.wait()
        return b""

    def exit_code(self):
        return 0

    def close(self):
        pass

    def isalive(self):
        return not self.done.is_set()

    def terminate(self, force=False):
        self.done.set()

    def resize(self, cols, rows):
        pass

    def write(self, data, writer=None):
        pass

    def forget_writer(self, writer):
        pass


def _register_py_harness() -> None:
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-c", "pass"]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


@pytest.fixture
def spawns(home, monkeypatch):
    """Records the thread each spawn ran on; the spawn blocks 0.3 s, the
    size of the stall it stands for."""
    _register_py_harness()
    seen = []

    def fake_spawn(argv, *, env, cwd, cols, rows, **kw):
        seen.append(threading.get_ident())
        threading.Event().wait(0.3)
        return _Pty()

    monkeypatch.setattr(pty_backend, "spawn", fake_spawn)
    return seen


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)


async def _ticks_during(coro):
    """Run ``coro`` while counting how often the loop gets to run a 10 ms
    timer: a spawn on the loop would leave that count near zero."""
    ticks = 0
    stop = False

    async def tick():
        nonlocal ticks
        while not stop:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.ensure_future(tick())
    try:
        result = await coro
    finally:
        stop = True
        await ticker
    return result, ticks


def test_launch_async_spawns_on_a_worker_thread(spawns):
    async def run():
        mgr = _manager()
        session = mgr.stage(SessionDef(name="a", harness="py"))
        started, ticks = await _ticks_during(mgr.launch_async(session))
        assert started is session and mgr.get("a") is session
        assert session.pid == _Pty.pid and session.argv
        assert spawns and spawns[0] != threading.get_ident()
        # 0.3 s of spawn: a loop that kept turning ran the 10 ms timer many
        # times; one held by the spawn would have run it once or twice.
        assert ticks >= 5
        session.pty.terminate()
        await asyncio.sleep(0.05)

    asyncio.run(run())


def test_respawn_async_relaunches_the_same_session_off_the_loop(spawns):
    async def run():
        mgr = _manager()
        mgr._retire(SessionDef(name="old", harness="py"),
                    {"created_at": "2026-08-24T08:30:00+00:00"})
        revived, ticks = await _ticks_during(mgr.respawn_async("old"))
        assert revived.created_at == "2026-08-24T08:30:00+00:00"
        assert revived.resumed_by_human is True
        assert mgr.get("old") is revived and not revived.exited
        assert spawns[0] != threading.get_ident() and ticks >= 5
        revived.pty.terminate()
        await asyncio.sleep(0.05)

    asyncio.run(run())


def test_the_fake_pty_reports_eof_only_when_the_test_ends_it(spawns):
    """The fixture's PTY must not tell the session it died on a timer.

    ``read`` returning ``b""`` is how a PTY reports EOF, and the session's
    reader thread treats it as the program having ended. A deadline in the
    fake (it used to be ``done.wait(5)``) therefore killed every session five
    seconds after its spawn, however alive the test's own work still was --
    and ``-n 4`` slowed that work enough to cross it (claunch-prcea.1).
    """
    async def run():
        mgr = _manager()
        session = mgr.stage(SessionDef(name="a", harness="py"))
        await _ticks_during(mgr.launch_async(session))
        # Well past the 5 s the fake used to wait, while the session is idle:
        # nothing but the fixture's own EOF could end it here.
        await asyncio.sleep(5.5)
        assert session.exited is False, "the fake PTY declared EOF on a timer"
        session.pty.terminate()
        await asyncio.sleep(0.05)

    asyncio.run(run())


def test_the_create_disk_writes_run_off_the_loop(spawns, monkeypatch):
    """A create archives its opening task and writes the whole registry.

    Both are sqlite writes, and on the loop they stopped the daemon: 2 of the
    7 samples in a 3.783 s stall ran ``_registry_fields`` and
    ``remember_many`` on the loop through ``_launched`` (claunch-0ephi.21).
    ``launch_async`` hands both to one worker call and still returns only
    after they are on disk -- the durability contract the loop-side write
    had.
    """
    ran = []
    real = SessionManager._launch_disk_writes

    def recording(self, session):
        ran.append(threading.get_ident())
        return real(self, session)

    monkeypatch.setattr(SessionManager, "_launch_disk_writes", recording)

    async def run():
        mgr = _manager()
        session = mgr.stage(SessionDef(name="a", harness="py",
                                       task="ship the kanban needle"))
        loop_thread = threading.get_ident()
        await mgr.launch_async(session)
        assert ran and ran[0] != loop_thread, "the launch writes ran on the loop"
        # One worker call ran both writes, and both landed before the await
        # returned: the opening task and the registry record.
        tasks = [r for r in search_records.rows("a") if r["kind"] == "opening-task"]
        assert [r["text"] for r in tasks] == ["ship the kanban needle"]
        names = {e["def"]["name"] for e in db.open_default().load_all()}
        assert "a" in names
        session.pty.terminate()
        await asyncio.sleep(0.05)

    asyncio.run(run())


def test_a_failed_capture_or_registry_write_does_not_fail_the_launch(spawns, monkeypatch):
    """The two writes are best effort: a disk that refuses them costs the
    archive and the record, not the session (the contract claunch-0ephi.17
    set for its off-loop writes)."""
    from claude_launcher.daemon import manager as manager_mod

    def broken_capture(*args, **kwargs):
        raise sqlite3.OperationalError("disk is full")

    def broken_persist(self):
        raise RuntimeError("registry snapshot could not be built")

    monkeypatch.setattr(manager_mod.search_records, "capture_task", broken_capture)
    monkeypatch.setattr(SessionManager, "persist", broken_persist)

    async def run():
        mgr = _manager()
        session = mgr.stage(SessionDef(name="a", harness="py", task="a task"))
        launched = await mgr.launch_async(session)
        assert launched is session and mgr.get("a") is session
        assert session.pid == _Pty.pid
        session.pty.terminate()
        await asyncio.sleep(0.05)

    asyncio.run(run())


def test_a_failed_spawn_leaves_the_registry_as_the_sync_path_does(home, monkeypatch):
    _register_py_harness()

    def broken(argv, **kw):
        raise OSError("no such program")

    monkeypatch.setattr(pty_backend, "spawn", broken)

    async def run():
        mgr = _manager()
        mgr._retire(SessionDef(name="old", harness="py"), {"created_at": "2026-08-24T08:30:00+00:00"})
        record = mgr.get("old")
        with pytest.raises(OSError):
            await mgr.respawn_async("old")
        assert mgr.get("old") is record  # the exited record is kept

        staged = mgr.stage(SessionDef(name="new", harness="py"))
        with pytest.raises(OSError):
            await mgr.launch_async(staged)
        assert staged.pty is None

    asyncio.run(run())
