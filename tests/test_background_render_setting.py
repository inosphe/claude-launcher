"""``daemon.background_render_budget_kib`` = 0 switches background rendering
off, live, and the Settings endpoint applies it without a restart
(claunch-0ephi.1).

B1 a RenderBudget at rate 0 is off: enabled is False, take() never waits,
   set_rate() turns it on and off in place
B2 off -> an unattended feeder renders 0 bytes and keeps its (bounded) tail;
   a viewer that focuses the session gets the screen restored
B3 turning the budget off while a feeder is mid-queue stops it at the next
   slice; turning it on again resumes through the budget
B4 the status branches that trust the grid (heuristic status, idle_since,
   capture) take the parked path when the *budget* is off, for a harness
   that does render in the background
B5 delivery readiness reads the same parked path (output timing), so a
   message to a background session is not blocked by a stale grid
B6 many sessions switching on at once render a bounded amount per wake
B7 the manager applies delay and budget to the shared bucket and every
   session; the Settings endpoint validates, saves and applies live
B8 a saved value is what the daemon builds its manager with at start,
   through the function the daemon itself calls (claunch-kxuyb)
B9 a fresh bucket starts with one second of burst; one switched on by
   set_rate starts empty (claunch-kxuyb)
B10 applying the settings while the budget is off wakes no background
    session, so saving 0 renders nothing (claunch-kxuyb)
"""

from __future__ import annotations

import asyncio
import time
import types

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import screen as screen_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.screen import RenderBudget, ScreenFeeder, ScreenState
from claude_launcher.daemon.session import (
    STATUS_BUSY,
    STATUS_IDLE,
    Session,
)

BEARER = {"Authorization": "Bearer sekrit"}
URL = "/api/background-render-setting"


def _screen_text(screen: ScreenState) -> str:
    return "\n".join(screen.render_screen())


# --------------------------------------------------------------------------- #
# B1
# --------------------------------------------------------------------------- #
def test_budget_rate_zero_is_off_and_set_rate_changes_it_in_place():
    budget = RenderBudget(0)
    assert not budget.enabled
    budget.set_rate(64 * 1024)
    assert budget.enabled and budget.rate == 64 * 1024
    budget.set_rate(0)
    assert not budget.enabled and budget.rate == 0

    async def run():
        # Off never makes anyone wait, whatever is asked for.
        started = time.monotonic()
        await asyncio.wait_for(budget.take(10_000_000), 0.5)
        assert time.monotonic() - started < 0.2

    asyncio.run(run())


def test_budget_default_and_garbage_rates():
    assert RenderBudget().enabled
    budget = RenderBudget()
    budget.set_rate(float("nan"))
    assert not budget.enabled
    budget.set_rate("not a number")
    assert budget.enabled and budget.rate == screen_mod.BACKGROUND_RENDER_BUDGET


def test_a_fresh_bucket_holds_a_second_of_burst_and_a_switched_on_one_starts_empty():
    rate = 64 * 1024

    async def run():
        fresh = RenderBudget(rate)
        started = time.monotonic()
        await asyncio.wait_for(fresh.take(rate), 0.5)  # the whole burst, no wait
        assert time.monotonic() - started < 0.1

        later = RenderBudget(0)
        later.set_rate(rate)  # tails parked while it was off must not burst
        started = time.monotonic()
        await asyncio.wait_for(later.take(rate // 8), 2.0)
        assert time.monotonic() - started >= 0.05  # paid at the rate

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# B2, B3
# --------------------------------------------------------------------------- #
def test_off_renders_nothing_in_background_and_a_viewer_restores_the_screen():
    async def run():
        focused = False
        screen = ScreenState(40, 5)
        budget = RenderBudget(0)
        feeder = ScreenFeeder(
            screen, foreground=lambda: focused, budget=budget, background_delay=0.0
        )
        renders = []
        real = feeder._render
        feeder._render = lambda data: (renders.append(len(data)), real(data))[1]

        feeder.submit(b"hello parked world\r\n")
        feeder.submit(b"second line\r\n")
        await asyncio.sleep(0.05)
        assert renders == []  # nothing reached pyte
        assert "hello" not in _screen_text(screen)
        assert feeder.pending_bytes > 0  # the tail is kept

        focused = True  # a viewer arrives
        feeder.wake()
        await asyncio.wait_for(feeder.drained(), 1.0)
        text = _screen_text(screen)
        assert "hello parked world" in text and "second line" in text
        assert feeder.pending_bytes == 0

    asyncio.run(run())


def test_off_keeps_only_the_bounded_tail():
    async def run():
        feeder = ScreenFeeder(
            ScreenState(40, 5),
            slice_size=64,  # the cap never goes below one slice
            foreground=lambda: False,
            budget=RenderBudget(0),
            background_max_pending=1024,
        )
        for _ in range(100):
            feeder.submit(b"x" * 100 + b"\r\n")
        assert feeder.pending_bytes <= 1024
        assert feeder.dropped_bytes > 0

    asyncio.run(run())


def test_switching_the_budget_off_then_on_while_running():
    async def run():
        screen = ScreenState(80, 5)
        budget = RenderBudget(10 * 1024 * 1024)
        feeder = ScreenFeeder(
            screen,
            slice_size=64,
            foreground=lambda: False,
            budget=budget,
            background_delay=0.02,
        )
        feeder.submit(b"A" * 64 * 40)  # 40 slices, ~0.8 s at the delay
        await asyncio.sleep(0.05)
        budget.set_rate(0)
        feeder.set_background_delay(0.02)  # wakes the pump so it sees the flag
        await asyncio.sleep(0.1)
        parked = feeder.pending_bytes
        assert 0 < parked < 64 * 40  # it rendered some, then stopped
        await asyncio.sleep(0.1)
        assert feeder.pending_bytes == parked  # and stays stopped

        budget.set_rate(10 * 1024 * 1024)
        feeder.wake()
        await asyncio.wait_for(feeder.drained(), 3.0)
        assert feeder.pending_bytes == 0

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# B4, B5
# --------------------------------------------------------------------------- #
def _session_double(budget: RenderBudget, harness_flag: bool = True) -> Session:
    """A Session that skips __init__, with a real feeder on ``budget``."""
    s = object.__new__(Session)
    s.exited = False
    s._saw_output = True
    s._focused_subscribers = set()
    s.screen = ScreenState(40, 5)
    s.sdef = types.SimpleNamespace(harness="claude", name="t")
    s._activity = types.SimpleNamespace(busy=lambda _window: False)
    s._last_output_mono = time.monotonic()
    s._feeder = ScreenFeeder(
        s.screen,
        foreground=s.is_focused,
        budget=budget,
        background_render=harness_flag,
    )
    s.idle_threshold = 2.0
    return s


def test_background_render_property_follows_the_budget_and_the_harness():
    budget = RenderBudget(1024)
    s = _session_double(budget, harness_flag=True)
    assert s.background_render is True
    budget.set_rate(0)
    assert s.background_render is False  # the budget switched it off
    budget.set_rate(1024)
    assert s.background_render is True
    s.background_render = False  # the harness declaration still wins
    assert s.background_render is False


def test_status_branches_use_output_timing_while_the_budget_is_off():
    async def run():
        budget = RenderBudget(0)
        s = _session_double(budget)
        s._last_output_mono = time.monotonic()
        # The grid is parked and stale: recent output reads busy ...
        assert s._heuristic_status(2.0) == STATUS_BUSY
        assert s.status(2.0) == STATUS_BUSY
        assert s.idle_since() is None
        # ... and silence for the threshold reads idle, with its duration.
        s._last_output_mono = time.monotonic() - 5.0
        assert s._heuristic_status(2.0) == STATUS_IDLE
        assert s.status(2.0) == STATUS_IDLE
        assert s.idle_since() >= 5.0
        # A viewer makes the grid the signal again (tracker, not timing).
        s._focused_subscribers.add(object())
        s.tracker = types.SimpleNamespace(
            idle_for=lambda now: 0.0, last_change_at=lambda row: None
        )
        assert s.idle_since() is None

    asyncio.run(run())


def test_capture_renders_the_tail_parked_by_the_budget():
    async def run():
        s = _session_double(RenderBudget(0))
        s._feeder.submit(b"parked by budget\r\n")
        await asyncio.sleep(0.05)
        assert "parked" not in _screen_text(s.screen)
        assert any("parked by budget" in line for line in s.capture())

    asyncio.run(run())


def test_delivery_readiness_does_not_wait_on_the_stale_grid():
    """_await_readable gates on bracketed paste (tracked at submit, not in
    the pump) and the heuristic status: both are unaffected by parking."""

    async def run():
        s = _session_double(RenderBudget(0))
        s._input_ready = False
        s._started_mono = time.monotonic()
        s.sdef = types.SimpleNamespace(harness="claude", name="t")
        s._feeder.submit(b"\x1b[?2004h")  # DECSET 2004: the TUI took the keyboard
        assert s.screen.bracketed_paste
        s._last_output_mono = time.monotonic() - 10.0  # quiet since
        assert s._heuristic_status(2.0) == STATUS_IDLE

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# B6
# --------------------------------------------------------------------------- #
def test_many_sessions_switched_on_together_render_a_bounded_amount_per_wake():
    async def run():
        budget = RenderBudget(0)
        feeders = []
        for _ in range(30):
            feeders.append(
                ScreenFeeder(
                    ScreenState(80, 5),
                    foreground=lambda: False,
                    budget=budget,
                    background_delay=0.05,
                )
            )
        for f in feeders:
            f.submit(b"y" * screen_mod.BACKGROUND_PENDING_MAX)
        # The tail each parked feeder holds is capped.
        assert all(f.pending_bytes <= screen_mod.BACKGROUND_PENDING_MAX for f in feeders)
        rendered = []
        for f in feeders:
            real = f._render
            f._render = lambda data, real=real: (rendered.append(len(data)), real(data))[1]
        budget.set_rate(256 * 1024)
        for f in feeders:
            f.wake()
        await asyncio.sleep(0.2)
        # Every pump renders its first slice at once, then waits on the
        # shared budget: at most one SLICE per session plus what the bucket
        # lets through in that window.
        allowed = 30 * screen_mod.SLICE + 256 * 1024 * 0.2 + 256 * 1024
        assert sum(rendered) <= allowed
        for f in feeders:
            f.drain_now(tail=0)

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# B7
# --------------------------------------------------------------------------- #
def test_manager_applies_delay_and_budget_to_the_bucket_and_every_session():
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    applied = []
    mgr._sessions = {
        "a": types.SimpleNamespace(apply_background_render=applied.append),
        "b": types.SimpleNamespace(apply_background_render=applied.append),
        "dead": types.SimpleNamespace(),  # a DeadSession has no feeder
    }
    mgr.apply_background_render(delay=0.2, budget_kib=0)
    assert mgr.background_render_delay == 0.2
    assert not mgr.render_budget.enabled
    assert applied == [0.2, 0.2]
    mgr.apply_background_render(delay=0.05, budget_kib=128)
    assert mgr.render_budget.rate == 128 * 1024


def test_applying_settings_while_off_wakes_no_background_session():
    async def run():
        budget = RenderBudget(0)
        session = _session_double(budget)
        session._feeder.submit(b"hello")
        parked = session._feeder.pending_bytes
        assert parked == 5

        session.apply_background_render(0.05)  # what saving 0 does per session
        await asyncio.sleep(0.1)
        assert session._feeder.pending_bytes == parked  # not even one slice
        assert "hello" not in _screen_text(session.screen)

        # Back on: the same call wakes it and the tail renders.
        budget.set_rate(10 * 1024 * 1024)
        session.apply_background_render(0.0)
        await asyncio.wait_for(session._feeder.drained(), 2.0)
        assert "hello" in _screen_text(session.screen)

    asyncio.run(run())


def test_applying_settings_while_off_still_wakes_an_attached_session():
    async def run():
        budget = RenderBudget(0)
        session = _session_double(budget)
        session._focused_subscribers = {object()}  # a viewer is attached
        session._feeder.submit(b"hello")
        session.apply_background_render(0.0)
        await asyncio.wait_for(session._feeder.drained(), 2.0)
        assert "hello" in _screen_text(session.screen)

    asyncio.run(run())


def _with_client(body):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, mgr)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _saved():
    block = store.load().get("daemon") or {}
    return block.get("background_render_budget_kib"), block.get("background_render_delay")


def test_get_answers_defaults_and_what_the_daemon_runs_with(home):
    async def body(client, mgr):
        resp = await client.get(URL, headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["budget_kib"] == 256.0 and data["delay"] == 0.05
        assert data["enabled"] is True
        assert data["defaults"] == {"budget_kib": 256.0, "delay": 0.05}
        assert data["running"]["enabled"] is True

    _with_client(body)


def test_put_zero_saves_and_applies_live_without_a_restart(home):
    async def body(client, mgr):
        resp = await client.put(URL, headers=BEARER, json={"budget_kib": 0})
        assert resp.status == 200
        data = await resp.json()
        assert data["budget_kib"] == 0.0 and data["enabled"] is False
        assert data["running"]["enabled"] is False
        assert not mgr.render_budget.enabled  # the running daemon changed
        assert _saved()[0] == 0.0  # and the file

        resp = await client.put(URL, headers=BEARER, json={"budget_kib": 512, "delay": 0.1})
        data = await resp.json()
        assert data["running"]["budget_kib"] == 512.0
        assert mgr.background_render_delay == 0.1
        assert _saved() == (512.0, 0.1)

    _with_client(body)


def test_put_rejects_bad_values_and_leaves_the_file_alone(home):
    async def body(client, mgr):
        for bad in (
            {"budget_kib": -1},
            {"budget_kib": True},
            {"budget_kib": "256"},
            {"delay": -0.5},
            {"delay": float("inf")},
            {},
        ):
            resp = await client.put(URL, headers=BEARER, json=bad)
            assert resp.status == 400, bad
        assert _saved() == (None, None)
        assert mgr.render_budget.enabled

    _with_client(body)


# --------------------------------------------------------------------------- #
# B8
# --------------------------------------------------------------------------- #
def test_a_saved_zero_is_what_the_next_start_builds_its_manager_with(home):
    """The daemon builds its manager through ``_build_session_manager``; the
    round trip calls that function."""
    from claude_launcher.daemon import __main__ as daemon_main

    async def body(client, mgr):
        await client.put(URL, headers=BEARER, json={"budget_kib": 0, "delay": 0.25})

    _with_client(body)
    next_start = daemon_main._build_session_manager(store.daemon_config())
    assert not next_start.render_budget.enabled
    assert next_start.background_render_delay == 0.25
