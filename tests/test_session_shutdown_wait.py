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
