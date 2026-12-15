"""The heavy lane of the measurement window (claunch-hco3e, user decision
d-heavy) and the teardown reason on reaped runs.

A heavy run is a non-pytest command -- a UBT build, gen_dts, a headless
editor, PIE, a GTest binary -- taken with ``claunch window run --class heavy``.
It holds a lane of ``window_heavy_cap`` (default 1) of its own: it spends no
pytest worker budget, and it neither blocks nor waits on sweep and targeted
runs. Before the class existed a UBT run queued as a sweep (2026-12-15, w2
``997 ubt`` waited 1223 s in the sweep queue).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace

from claude_launcher import store, test_window
from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.window import WindowManager


class _Manager:
    def __init__(self):
        self.states = {}

    def set(self, name: str, exited: bool) -> None:
        self.states[name] = exited

    def get(self, name: str):
        if name not in self.states:
            raise KeyError(name)
        return SimpleNamespace(exited=self.states[name])


def _make(tmp_path, *, caps=(1, 0), lanes=False, manager=None, **limits) -> WindowManager:
    if not lanes:
        limits.setdefault("lane_targeted", 0)
        limits.setdefault("lane_sweep", 0)
    shape = dict(window_mod.DEFAULT_LIMITS, **limits)
    return WindowManager(
        manager,
        caps=lambda: caps,
        limits=lambda: shape,
        state_path=tmp_path / "window.json",
        cores=32,
    )


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_heavy_is_a_window_class_everywhere_it_is_named():
    assert window_mod.HEAVY == "heavy" and "heavy" in window_mod.CLASSES
    assert test_window.HEAVY == "heavy" and "heavy" in test_window.CLASSES
    # The one config key, in the daemon defaults (d-heavy: one place).
    assert store.DAEMON_DEFAULTS["window_heavy_cap"] == 1
    assert window_mod.DEFAULT_CAPS["heavy_cap"] == 1
    assert "heavy_cap" in window_mod.LIMIT_BOUNDS


def test_the_heavy_lane_holds_one_run_and_queues_the_next(tmp_path):
    async def run():
        w = _make(tmp_path)
        first = await w.acquire("heavy", session="w2", pid=os.getpid(), label="997 ubt")
        assert first["granted"]
        second = await w.acquire("heavy", session="w3", pid=os.getpid(), label="gen_dts")
        assert not second["granted"]
        assert "heavy lane (1)" in second["reason"]
        assert "w2" in second["reason"]
        w.release(grant_id=first["grant_id"])
        third = await w.acquire("heavy", session="w3", pid=os.getpid())
        assert third["granted"]
        w.release(grant_id=third["grant_id"])
    asyncio.run(run())


def test_a_waiting_heavy_run_gets_the_lane_when_it_frees(tmp_path):
    async def run():
        w = _make(tmp_path)
        first = await w.acquire("heavy", session="w2", pid=os.getpid())
        waiter = asyncio.create_task(
            w.acquire("heavy", session="w3", pid=os.getpid(), wait=5))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        w.release(grant_id=first["grant_id"])
        got = await waiter
        assert got["granted"]
        w.release(grant_id=got["grant_id"])
    asyncio.run(run())


def test_heavy_and_an_exclusive_sweep_do_not_block_each_other(tmp_path):
    async def run():
        w = _make(tmp_path)
        sweep = await w.acquire("sweep", session="leader", pid=os.getpid())
        assert sweep["granted"]
        heavy = await w.acquire("heavy", session="w2", pid=os.getpid())
        assert heavy["granted"]
        # Targeted is still kept out by the exclusive sweep.
        refused = await w.acquire("targeted", session="w4", pid=os.getpid())
        assert not refused["granted"]
        w.release(grant_id=sweep["grant_id"])
        # A sweep starts while a heavy run holds: the heavy one is not pytest.
        again = await w.acquire("sweep", session="leader", pid=os.getpid())
        assert again["granted"], again
        w.release(grant_id=again["grant_id"])
        w.release(grant_id=heavy["grant_id"])
    asyncio.run(run())


def test_heavy_spends_no_worker_budget(tmp_path):
    async def run():
        w = _make(tmp_path, worker_budget=4, targeted_width=4, targeted_per_session=0)
        heavy = await w.acquire("heavy", session="w2", pid=os.getpid())
        assert heavy["granted"]
        assert w.workers_in_use() == 0
        targeted = await w.acquire("targeted", session="w4", pid=os.getpid(), workers=4)
        assert targeted["granted"], targeted
        assert w.workers_in_use() == 4
        w.release(grant_id=targeted["grant_id"])
        w.release(grant_id=heavy["grant_id"])
    asyncio.run(run())


def test_heavy_is_its_own_lane_under_worker_lanes(tmp_path):
    async def run():
        w = _make(tmp_path, lanes=True)
        assert w._lanes() is not None
        heavy = await w.acquire("heavy", session="w2", pid=os.getpid())
        assert heavy["granted"]
        sweep = await w.acquire("sweep", session="leader", pid=os.getpid())
        assert sweep["granted"], sweep
        targeted = await w.acquire("targeted", session="w4", pid=os.getpid(), workers=1)
        assert targeted["granted"], targeted
        for g in (heavy, sweep, targeted):
            w.release(grant_id=g["grant_id"])
    asyncio.run(run())


def test_a_queued_heavy_run_does_not_hold_back_a_sweep(tmp_path):
    async def run():
        w = _make(tmp_path)
        heavy = await w.acquire("heavy", session="w2", pid=os.getpid())
        queued = asyncio.create_task(
            w.acquire("heavy", session="w3", pid=os.getpid(), wait=5))
        await asyncio.sleep(0.05)
        sweep = await w.acquire("sweep", session="leader", pid=os.getpid())
        assert sweep["granted"], sweep
        w.release(grant_id=sweep["grant_id"])
        w.release(grant_id=heavy["grant_id"])
        got = await queued
        w.release(grant_id=got["grant_id"])
    asyncio.run(run())


def test_the_heavy_cap_is_read_from_the_caps(tmp_path):
    async def run():
        w = _make(tmp_path, caps=(1, 0, 2))
        a = await w.acquire("heavy", session="w2", pid=os.getpid())
        b = await w.acquire("heavy", session="w3", pid=os.getpid())
        c = await w.acquire("heavy", session="w4", pid=os.getpid())
        assert a["granted"] and b["granted"] and not c["granted"]
        assert "heavy lane (2)" in c["reason"]
        for g in (a, b):
            w.release(grant_id=g["grant_id"])
    asyncio.run(run())


def test_a_run_reaped_in_a_teardown_names_the_teardown(tmp_path):
    """2026-12-15 16:42: a restart's teardown ended six runs and each history
    row read only ``holder exited``, the same as a crash."""
    async def run():
        manager = _Manager()
        manager.set("w2", exited=False)
        w = _make(tmp_path, manager=manager)
        held = await w.acquire("heavy", session="w2", pid=_dead_pid(), bound=True,
                               label="997 ubt")
        assert held["granted"]
        w.note_teardown("restart")
        assert w._reap()
        line = w.history()["entries"][0]
        assert line["grant_id"] == held["grant_id"]
        assert line["end"] == "reaped"
        assert line["reason"] == "daemon restart teardown: holder exited"
    asyncio.run(run())


def test_a_reap_outside_a_teardown_keeps_its_plain_reason(tmp_path):
    async def run():
        manager = _Manager()
        manager.set("w2", exited=False)
        w = _make(tmp_path, manager=manager)
        held = await w.acquire("heavy", session="w2", pid=_dead_pid(), bound=True)
        assert held["granted"]
        assert w._reap()
        assert w.history()["entries"][0]["reason"] == "holder exited"
    asyncio.run(run())


def test_a_pytest_under_a_heavy_grant_asks_for_its_own(monkeypatch):
    """A heavy grant spends no pytest budget, so a pytest started inside a
    ``window run --class heavy`` must not ride on it."""
    heavy = test_window.WindowGrant(cls="heavy", grant_id="g1", advisory_n=1,
                                    source="daemon", wait_seconds=0.0, session="w2")
    monkeypatch.setattr(test_window, "inherited_grant", lambda: heavy)
    monkeypatch.setattr(test_window, "_runner_grant", lambda: None)
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: None)
    monkeypatch.setenv(test_window.WINDOW_MODE_ENV, "")
    try:
        got = test_window.acquire("targeted", wait=0)
    except test_window.WindowUnavailable:
        got = None
    assert got is not heavy
