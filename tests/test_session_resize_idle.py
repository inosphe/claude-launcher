"""A viewer's resize must not wake an idle session (claunch-kv2gm).

Opening a session in the dashboard resizes its PTY to the viewer's terminal,
and the program answers SIGWINCH by repainting. Neither is the agent doing
anything, yet both used to restart :meth:`Session.idle_since` from zero --
which kept ``claunch gate session-idle`` (gds-job-v2's end condition) from
ever passing while somebody watched. The agent's own output after the
repaint window must still count.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from claude_launcher.daemon import session as session_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.session import STATUS_IDLE, Session


class _Pty:
    def __init__(self) -> None:
        self.sizes = []

    def resize(self, cols: int, rows: int) -> None:
        self.sizes.append((cols, rows))


def _hashes(rows: int, salt: int = 0):
    return tuple(salt * 1000 + i for i in range(rows))


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


def _session(tmp_path, harness: str) -> Session:
    s = Session(
        SessionDef(name=f"resize-{harness}", harness=harness, cwd=str(tmp_path)),
        idle_threshold=2,
        scrollback=20,
    )
    s.pty = _Pty()
    return s


def _close(s: Session) -> None:
    s._feeder.close()
    s._log.close()


def _settle(s: Session, clock, seconds: float) -> None:
    """``seconds`` pass with the screen unchanged, sampled as the loop would."""
    rows = len(s.tracker._prev) if s.tracker._prev is not None else s.sdef.rows
    salt = s._test_salt
    end = clock[0] + seconds
    while clock[0] < end:
        clock[0] = min(end, clock[0] + session_mod.SAMPLE_INTERVAL)
        s.tracker.sample(_hashes(rows, salt), clock[0])


def _idle_session(tmp_path, clock, harness: str = "claude") -> Session:
    s = _session(tmp_path, harness)
    s._test_salt = 1
    s._on_output(b"done.\r\n> ")
    s.tracker.sample(_hashes(s.sdef.rows, 1), clock[0])
    _settle(s, clock, 700)
    assert s.status() == STATUS_IDLE
    assert s.idle_since() == pytest.approx(700, abs=1)
    return s


def _viewer_opens(s: Session, clock, cols: int = 455, rows: int = 81) -> None:
    """A viewer attaches: the PTY is resized, the TUI repaints for a moment."""
    s.resize(cols, rows)
    s._test_salt = 2
    for _ in range(3):
        clock[0] += session_mod.SAMPLE_INTERVAL
        s._on_output(b"\x1b[2J\x1b[Hdone.\r\n> ")
        s.tracker.sample(_hashes(rows, 2), clock[0])


@pytest.mark.parametrize("focused", [False, True])
def test_resize_and_repaint_keep_idle_running(home, tmp_path, clock, monkeypatch, focused):
    async def run():
        s = _idle_session(tmp_path, clock)
        monkeypatch.setattr(s, "is_focused", lambda: focused)
        try:
            _viewer_opens(s, clock)
            assert s.pty.sizes == [(455, 81)]
            assert s.status() == STATUS_IDLE
            assert s.idle_since() == pytest.approx(701.2, abs=1)
            _settle(s, clock, 30)
            assert s.idle_since() == pytest.approx(731.2, abs=1)
        finally:
            _close(s)
    asyncio.run(run())


def test_real_output_after_the_repaint_still_wakes(home, tmp_path, clock):
    async def run():
        s = _idle_session(tmp_path, clock)
        try:
            _viewer_opens(s, clock)
            _settle(s, clock, 30)
            s._test_salt = 3  # the agent writes something new
            clock[0] += session_mod.SAMPLE_INTERVAL
            s._on_output(b"working...\r\n")
            s.tracker.sample(_hashes(81, 3), clock[0])
            assert s.idle_since() is None
            _settle(s, clock, 5)
            assert s.idle_since() == pytest.approx(5, abs=0.5)
        finally:
            _close(s)
    asyncio.run(run())


def test_parked_grid_ignores_the_repaint_output(home, tmp_path, clock, monkeypatch):
    """pi (``background_render: false``) unwatched is judged by PTY silence:
    the repaint bytes must not restart it, the agent's later bytes must."""
    async def run():
        s = _idle_session(tmp_path, clock, harness="pi")
        monkeypatch.setattr(s, "is_focused", lambda: False)
        assert not s.background_render
        try:
            _viewer_opens(s, clock)
            assert s.idle_since() == pytest.approx(701.2, abs=1)
            clock[0] += 30
            assert s.idle_since() == pytest.approx(731.2, abs=1)
            s._on_output(b"agent writes\r\n")
            clock[0] += 3
            assert s.idle_since() == pytest.approx(3, abs=0.5)
        finally:
            _close(s)
    asyncio.run(run())


def test_resize_of_a_busy_session_changes_nothing(home, tmp_path, clock):
    """No grace is taken while the session is not idle: a working agent's
    output right after a resize is still activity."""
    async def run():
        s = _session(tmp_path, "claude")
        s._test_salt = 1
        try:
            s._on_output(b"start\r\n")
            s.tracker.sample(_hashes(s.sdef.rows, 1), clock[0])
            clock[0] += 0.4
            s.tracker.sample(_hashes(s.sdef.rows, 5), clock[0])  # still changing
            assert s.idle_since() is None
            s.resize(200, 50)
            clock[0] += 0.4
            s._on_output(b"more\r\n")
            s.tracker.sample(_hashes(50, 6), clock[0])
            assert s.tracker.idle_for(clock[0]) == 0.0
        finally:
            _close(s)
    asyncio.run(run())


def test_spinner_through_the_viewer_resize_keeps_idle_running(home, tmp_path, clock):
    """claude's idle screen redraws a spinner/clock row on every sample: its
    classification as animated must survive the resize hold (review of
    3bce9166)."""
    async def run():
        s = _session(tmp_path, "claude")
        tick = [0]

        def screen(rows, spin_row):
            tick[0] += 1
            h = list(_hashes(rows, 1))
            h[spin_row] = 10**9 + tick[0]
            return tuple(h)

        def run_for(seconds, rows, spin_row):
            end = clock[0] + seconds
            while clock[0] < end:
                clock[0] = min(end, clock[0] + session_mod.SAMPLE_INTERVAL)
                s.tracker.sample(screen(rows, spin_row), clock[0])

        try:
            s._on_output(b"done.\r\n> ")
            s.tracker.sample(screen(s.sdef.rows, s.sdef.rows - 1), clock[0])
            run_for(700, s.sdef.rows, s.sdef.rows - 1)
            assert s.status() == STATUS_IDLE
            before = s.idle_since()
            assert before == pytest.approx(700, abs=2)
            s.resize(455, 81)
            run_for(30, 81, 80)              # spinner now on the new last row
            assert s.status() == STATUS_IDLE
            assert s.idle_since() == pytest.approx(before + 30, abs=1)
        finally:
            _close(s)
    asyncio.run(run())
