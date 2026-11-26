"""The window's wait ceiling is a config key, 5400 s by default (claunch-wz0zd).

A queued acquire is cut at ``window_max_wait`` seconds. Until claunch-wz0zd
the ceiling was the constant 1800 s, and with every targeted slot held for
36-48 min the first waiter expired and went to the back of the queue. These
tests move the window's clock instead of waiting: ``window_mod.time`` is
swapped for a shim whose ``time``/``monotonic`` carry an offset, so only the
window's reading of the clock jumps, not asyncio's.
"""

from __future__ import annotations

import asyncio
import math
import os
import time as real_time
import types

import pytest

from claude_launcher import store, test_window
from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.window import WindowManager


class _Clock:
    """The window's clock, ``offset`` seconds ahead of the real one."""

    def __init__(self) -> None:
        self.offset = 0.0

    def install(self, monkeypatch) -> None:
        shim = types.SimpleNamespace(
            time=lambda: real_time.time() + self.offset,
            monotonic=lambda: real_time.monotonic() + self.offset,
            sleep=real_time.sleep,
        )
        monkeypatch.setattr(window_mod, "time", shim)


def _make(tmp_path, **kwargs) -> WindowManager:
    # The exclusive-sweep shape (lanes 0), as tests/test_daemon_window.py.
    shape = dict(window_mod.DEFAULT_LIMITS, lane_targeted=0, lane_sweep=0)
    return WindowManager(
        None,
        caps=lambda: (1, 0),
        limits=lambda: shape,
        state_path=tmp_path / "window.json",
        cores=32,
        **kwargs,
    )


async def _until(predicate, limit: float = 10.0) -> None:
    end = real_time.monotonic() + limit
    while not predicate():
        assert real_time.monotonic() < end, "condition not reached"
        await asyncio.sleep(0.02)


def _queued_sessions(w: WindowManager) -> list:
    return [q["session"] for q in w.status()["queue"]]


def test_the_default_ceiling_is_5400_everywhere():
    assert window_mod.MAX_WAIT == 5400.0
    assert store.DAEMON_DEFAULTS["window_max_wait"] == window_mod.MAX_WAIT
    assert test_window.DEFAULT_WAIT == window_mod.MAX_WAIT


def test_the_config_key_sets_the_ceiling(tmp_path, monkeypatch):
    cfg = dict(store.DAEMON_DEFAULTS, window_max_wait=0.3)
    monkeypatch.setattr(window_mod.store, "daemon_config", lambda doc=None: cfg)

    async def run():
        # No injected caps: everything, the ceiling too, comes from config.
        w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)
        assert w.max_wait() == 0.3
        assert w.status()["max_wait"] == 0.3
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        assert held["granted"]
        started = real_time.monotonic()
        result = await w.acquire("sweep", session="b", pid=os.getpid(), wait=60)
        assert real_time.monotonic() - started < 5.0
        assert result["granted"] is False and result["timeout"] is True
        assert w.status()["queue"] == []

    asyncio.run(run())


@pytest.mark.parametrize("value", [0, -5, "soon", None, math.inf, math.nan])
def test_an_unusable_config_value_reads_as_the_default(monkeypatch, value):
    cfg = dict(store.DAEMON_DEFAULTS, window_max_wait=value)
    monkeypatch.setattr(window_mod.store, "daemon_config", lambda doc=None: cfg)
    assert WindowManager._max_wait_from_config() == window_mod.MAX_WAIT


def test_a_waiter_past_1800s_keeps_its_place_and_is_granted(tmp_path, monkeypatch):
    clock = _Clock()
    clock.install(monkeypatch)

    async def run():
        w = _make(tmp_path)
        assert w.max_wait() == 5400.0
        assert (await w.acquire("sweep", session="a", pid=os.getpid()))["granted"]
        first = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=test_window.DEFAULT_WAIT))
        await _until(lambda: _queued_sessions(w) == ["b"])
        second = asyncio.create_task(
            w.acquire("sweep", session="c", pid=os.getpid(), wait=test_window.DEFAULT_WAIT))
        await _until(lambda: _queued_sessions(w) == ["b", "c"])

        # 2000 s on the window's clock: past the old 1800 s ceiling and past
        # aging_seconds (600), which raises both waiters alike.
        clock.offset = 2000.0
        await asyncio.sleep(window_mod.SHARED_POLL * 1.5)
        assert not first.done() and not second.done()
        assert _queued_sessions(w) == ["b", "c"]

        holder = w.status()["holders"][0]["grant_id"]
        assert w.release(holder)
        granted = await asyncio.wait_for(first, timeout=10)
        assert granted["granted"] is True
        assert _queued_sessions(w) == ["c"]

        # Past the 5400 s ceiling the waiter ends as it always did.
        clock.offset = 5400.0 + 5.0
        ended = await asyncio.wait_for(second, timeout=10)
        assert ended["granted"] is False and ended["timeout"] is True
        assert "window" in ended
        assert _queued_sessions(w) == []

    asyncio.run(run())


def test_a_client_wait_longer_than_the_ceiling_is_cut(tmp_path, monkeypatch):
    clock = _Clock()
    clock.install(monkeypatch)

    async def run():
        w = _make(tmp_path, max_wait=100.0)
        assert (await w.acquire("sweep", session="a", pid=os.getpid()))["granted"]
        task = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=10_000))
        await _until(lambda: _queued_sessions(w) == ["b"])
        entry = w._queued(w.status()["queue"][0]["grant_id"])
        assert entry["wait_deadline"] - window_mod.time.time() == pytest.approx(100.0, abs=5)
        clock.offset = 101.0
        ended = await asyncio.wait_for(task, timeout=10)
        assert ended["granted"] is False and ended["timeout"] is True

    asyncio.run(run())


def test_the_cli_waits_default_to_the_ceiling():
    import argparse

    from claude_launcher import cli_window

    parser = argparse.ArgumentParser()
    cli_window.register(parser.add_subparsers(dest="command"))
    acquire = parser.parse_args(["window", "acquire", "--wait"])
    assert acquire.wait == test_window.DEFAULT_WAIT
    run = parser.parse_args(["window", "run", "--", "true"])
    assert run.wait == test_window.DEFAULT_WAIT


def test_the_client_read_timeout_outlasts_a_5400s_wait():
    """The HTTP read limit is the wait + 5 s, so a 5400 s long-poll is not cut
    by the client before the daemon answers it."""
    sent = []

    class _Client:
        def post(self, path, body, timeout):
            sent.append((path, body["wait"], timeout))
            return {"granted": False, "timeout": True}

    body = {"wait": test_window.DEFAULT_WAIT}
    answer, _ = test_window._post_acquire(_Client(), body, test_window.DEFAULT_WAIT,
                                          real_time.monotonic())
    assert answer["timeout"]
    assert sent == [("/api/window/acquire", 5400.0, 5405.0)]


RID = "0123456789ab"


def test_a_long_poll_past_1800s_still_notices_its_client_and_rejoins(tmp_path, monkeypatch):
    """Past the old ceiling the connection check still runs: a client gone at
    3000 s is detached with its place kept, and its rejoin keeps the deadline
    of the first request (5400 s from the start), not a new one."""
    clock = _Clock()
    clock.install(monkeypatch)
    monkeypatch.setattr(window_mod, "GONE_POLL", 0.05)

    async def run():
        w = _make(tmp_path)
        assert (await w.acquire("sweep", session="a", pid=os.getpid()))["granted"]
        left = {"gone": False}
        waiter = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=test_window.DEFAULT_WAIT,
            bound=True, request_id=RID, gone=lambda: left["gone"]))
        await _until(lambda: _queued_sessions(w) == ["b"])
        deadline = w._queued(RID)["wait_deadline"]

        clock.offset = 3000.0
        await asyncio.sleep(0.2)
        assert not waiter.done()
        left["gone"] = True
        assert await asyncio.wait_for(waiter, 5) == {"granted": False, "disconnected": True}
        assert w._queued(RID)["detached_at"]

        back = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=test_window.DEFAULT_WAIT,
            bound=True, request_id=RID))
        await _until(lambda: "detached_at" not in w._queued(RID))
        assert w._queued(RID)["wait_deadline"] == pytest.approx(deadline)
        clock.offset = 5400.0 + 5.0
        ended = await asyncio.wait_for(back, 10)
        assert ended["granted"] is False and ended["timeout"] is True

    asyncio.run(run())
