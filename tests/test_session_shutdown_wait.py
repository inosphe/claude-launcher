"""``Session.shutdown`` returns when the program ends, not on its next poll.

claunch-8x1ir: the wait after the terminate signal was ``asyncio.sleep(0.1)``
in a loop, so every shutdown of a live session took at least one 0.1 s poll
even though the child was gone in milliseconds -- 50 shutdowns cost about
4.8 s of ``test_spawn_api``'s run. ``_finish`` now sets an event the wait
listens on; the grace window and the forced end after it are unchanged.

Both cases run a real PTY child. The poll is stretched past the grace window
so that only the event can end the wait early: without it the first case
would sit out the whole grace and take the forced path.
"""

from __future__ import annotations

import asyncio
import time

from claude_launcher.daemon import paths
from claude_launcher.daemon import session as session_mod
from claude_launcher.daemon.harness import SessionDef
from test_daemon_e2e import _manager, _register_py_harness, _wait_screen


def _spy_terminate(session):
    """Record each ``pty.terminate(force=...)`` call; ``hold`` drops the soft
    one, standing in for a program that ignores the polite signal."""
    calls = []
    real = session.pty.terminate
    hold = {"soft": False}

    def terminate(force: bool = False):
        calls.append(force)
        if not force and hold["soft"]:
            return
        real(force=force)

    session.pty.terminate = terminate
    return calls, hold


def test_shutdown_returns_when_the_program_ends(home, tmp_path, monkeypatch):
    _register_py_harness()
    monkeypatch.setattr(session_mod, "SHUTDOWN_POLL", 60.0)

    async def run():
        mgr = _manager()
        session = mgr.create(SessionDef(name="t1", harness="py", cwd=str(tmp_path)))
        await _wait_screen(session, "READY")
        calls, _ = _spy_terminate(session)
        started = time.monotonic()
        await session.shutdown(grace=30.0)
        return session, calls, time.monotonic() - started

    session, calls, elapsed = asyncio.run(run())
    assert session.exited
    # Only the polite signal went out: the program ended inside the grace,
    # and the wait heard it rather than sitting out the 30 s window.
    assert calls == [False], calls
    assert elapsed < 10.0, elapsed


def test_a_program_that_does_not_end_is_forced_after_the_grace(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        session = mgr.create(SessionDef(name="t2", harness="py", cwd=str(tmp_path)))
        await _wait_screen(session, "READY")
        calls, hold = _spy_terminate(session)
        hold["soft"] = True
        started = time.monotonic()
        await session.shutdown(grace=0.5)
        return session, calls, time.monotonic() - started

    session, calls, elapsed = asyncio.run(run())
    assert session.exited
    # The soft signal, then -- once the grace ran out -- the forced one.
    assert calls == [False, True], calls
    assert elapsed >= 0.5, elapsed


def _slow_drain(session, seconds: float) -> None:
    """Make the off-loop tail drain take ``seconds``, so the finish task
    outlives ``exited`` -- the window the restart guard and archive race."""

    real = session._feeder.drain_now_async

    async def slow() -> None:
        await asyncio.sleep(seconds)
        await real()

    session._feeder.drain_now_async = slow


def test_shutdown_waits_for_the_drained_tail_and_its_hook(home, tmp_path):
    """``shutdown`` returns after the record is written and the hook ran.

    claunch-0ephi.6 review: ``_finish`` sets ``exited`` before it drains the
    tail off the loop, so a shutdown that only watched ``exited`` would
    return while ``_write_meta`` and ``on_exit`` were still pending -- an
    archive moved the directory out from under the late meta write.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        session = mgr.create(SessionDef(name="t3", harness="py", cwd=str(tmp_path)))
        await _wait_screen(session, "READY")
        _slow_drain(session, 0.3)
        order = []
        session.on_exit = lambda s: order.append("hook")
        await session.shutdown(grace=10.0)
        order.append("returned")
        return session, order

    session, order = asyncio.run(run())
    assert session.exited and session._finished
    assert order == ["hook", "returned"], order
    meta = paths.session_dir("t3") / "meta.json"
    assert meta.exists()


def test_a_restart_guard_holds_the_hook_until_the_tail_is_finished(home, tmp_path):
    """Under the restart guard, exit hooks must not run.

    ``_restart_exit_hooks`` defers permanent-exit effects while a restart is
    undecided; ``_session_exited`` sees the guard and marks the hooks owed
    instead of running them. That only happens if ``on_exit`` fires before
    ``shutdown`` returns -- with an off-loop drain it fires later unless
    shutdown waits for the finish (claunch-0ephi.6 review).
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        session = mgr.create(SessionDef(name="t4", harness="py", cwd=str(tmp_path)))
        await _wait_screen(session, "READY")
        _slow_drain(session, 0.3)
        hooks = []
        mgr.exit_hooks.append(lambda s: hooks.append(s.sdef.name))
        with mgr._restart_exit_hooks(session):
            await session.shutdown(grace=10.0)
            # The finish -- and with it on_exit -- is done before shutdown
            # returns, so the guard already saw it.
            assert session._finished
            assert hooks == [], hooks
        return session, hooks

    asyncio.run(run())
