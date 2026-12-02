"""Per-pass cost of the periodic tasks (claunch-egz42).

A1 the default is on, and the four named tasks are the ones the summary has
   rows for
A2 count, total and the nearest-rank p50/p99 are computed from the recorded
   durations
A3 the window leaves passes older than it out, and the buffer drops the
   oldest passes instead of growing
A4 a disabled recorder reads no second clock and stores nothing
A5 ``measured`` records a sync and an async pass, and still records one that
   raised
A6 GET /api/periodic-tasks answers the table; PUT
   /api/periodic-tasks-setting {enabled: false} saves the setting and turns
   the running recorder off at once
"""

from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import cflow_watch, ctxsum, periodic_stats, screen, sysperf
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _with_client(body):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_default_is_on_and_names_the_four_tasks(home):
    assert store.DAEMON_DEFAULTS["periodic_stats"] is True
    assert periodic_stats.TASKS == (
        "cflow_watch.tick", "ctxsum.tick", "sysperf.tick", "screen._render",
    )


def test_each_periodic_pass_is_the_decorated_one():
    """The four call sites carry the decorator, so a rename or a rewritten
    body cannot silently drop a task from the table."""
    pairs = (
        (cflow_watch.WatchBoard.tick, periodic_stats.CFLOW_WATCH_TICK),
        (ctxsum.ContextSummaryClock.tick, periodic_stats.CTXSUM_TICK),
        (sysperf.SysPerf.tick, periodic_stats.SYSPERF_TICK),
        (screen.ScreenFeeder._render, periodic_stats.SCREEN_RENDER),
    )
    for fn, name in pairs:
        assert hasattr(fn, "__wrapped__"), f"{fn.__qualname__} is not measured"
        assert name in periodic_stats.TASKS


def test_summary_counts_total_and_nearest_rank_percentiles():
    clock = FakeClock()
    rec = periodic_stats.Recorder(clock=clock)
    for millis in range(1, 11):  # durations 1.0 .. 10.0 ms
        started = rec.begin()
        clock.advance(millis / 1000.0)
        rec.end(periodic_stats.SYSPERF_TICK, started)
    row = rec.summary(now=clock.now)[2]
    assert row["task"] == periodic_stats.SYSPERF_TICK
    assert row["count"] == 10
    assert row["total_ms"] == pytest.approx(55.0, abs=1e-6)
    # nearest rank: ceil(0.50 * 10) - 1 = 4 -> the 5th value; p99 -> the 10th
    assert row["p50_ms"] == pytest.approx(5.0, abs=1e-6)
    assert row["p99_ms"] == pytest.approx(10.0, abs=1e-6)
    assert row["max_ms"] == pytest.approx(10.0, abs=1e-6)


def test_the_window_leaves_older_passes_out():
    clock = FakeClock()
    rec = periodic_stats.Recorder(clock=clock)
    started = rec.begin()
    clock.advance(0.001)
    rec.end(periodic_stats.CTXSUM_TICK, started)   # at t=1000.000
    clock.advance(100.0)
    started = rec.begin()
    clock.advance(0.002)
    rec.end(periodic_stats.CTXSUM_TICK, started)   # at t=1100.001
    within = rec.summary(window_s=10.0, now=1105.0)[1]
    assert within["count"] == 1
    assert within["total_ms"] == pytest.approx(2.0, abs=1e-6)
    whole = rec.summary(window_s=2000.0, now=1105.0)[1]
    assert whole["count"] == 2


def test_the_buffer_keeps_the_newest_passes_and_does_not_grow():
    clock = FakeClock()
    rec = periodic_stats.Recorder(max_samples=3, clock=clock)
    for millis in range(1, 6):
        started = rec.begin()
        clock.advance(millis / 1000.0)
        rec.end(periodic_stats.SCREEN_RENDER, started)
    row = rec.summary(now=clock.now)[3]
    assert row["count"] == 3
    # 3 ms, 4 ms and 5 ms survive; 1 ms and 2 ms were dropped
    assert row["total_ms"] == pytest.approx(12.0, abs=1e-6)
    assert periodic_stats.Recorder(max_samples=3).max_samples == 3


def test_a_disabled_recorder_reads_no_second_clock_and_stores_nothing():
    reads = []

    def clock():
        reads.append(1)
        return 1.0

    rec = periodic_stats.Recorder(enabled=False, clock=clock)
    assert rec.begin() is None
    rec.end(periodic_stats.SCREEN_RENDER, rec.begin())
    assert reads == []
    assert all(row["count"] == 0 for row in rec.summary(now=1.0))
    assert rec.payload(now=1.0)["enabled"] is False


def test_measured_records_sync_and_async_passes_including_a_raising_one(monkeypatch):
    clock = FakeClock()
    rec = periodic_stats.Recorder(clock=clock)
    monkeypatch.setattr(periodic_stats, "RECORDER", rec)

    @periodic_stats.measured(periodic_stats.CFLOW_WATCH_TICK)
    def sync_pass():
        clock.advance(0.010)
        return "sync"

    @periodic_stats.measured(periodic_stats.CTXSUM_TICK)
    async def async_pass():
        clock.advance(0.020)
        return "async"

    @periodic_stats.measured(periodic_stats.SYSPERF_TICK)
    def failing_pass():
        clock.advance(0.005)
        raise RuntimeError("boom")

    assert sync_pass() == "sync"
    assert asyncio.run(async_pass()) == "async"
    with pytest.raises(RuntimeError):
        failing_pass()

    rows = {row["task"]: row for row in rec.summary(now=clock.now)}
    assert rows[periodic_stats.CFLOW_WATCH_TICK]["count"] == 1
    assert rows[periodic_stats.CTXSUM_TICK]["count"] == 1
    assert rows[periodic_stats.SYSPERF_TICK]["count"] == 1
    assert rows[periodic_stats.SCREEN_RENDER]["count"] == 0


def test_payload_has_one_row_per_task_and_the_window():
    rec = periodic_stats.Recorder(clock=FakeClock())
    data = rec.payload()
    assert data["enabled"] is True
    assert data["window_seconds"] == periodic_stats.WINDOW_S
    assert [row["task"] for row in data["tasks"]] == list(periodic_stats.TASKS)
    for row in data["tasks"]:
        assert set(row) == {"task", "count", "total_ms", "p50_ms", "p99_ms", "max_ms"}
        assert row["p50_ms"] is None and row["p99_ms"] is None


def test_get_answers_the_table_and_put_turns_recording_off_live(home):
    async def body(client):
        resp = await client.get("/api/periodic-tasks", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["enabled"] is periodic_stats.enabled()
        assert [row["task"] for row in data["tasks"]] == list(periodic_stats.TASKS)

        resp = await client.put(
            "/api/periodic-tasks-setting", json={"enabled": False}, headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["enabled"] is False
        assert data["default"] is True
        assert data["running"] is False
        block = store.load().get("daemon") or {}
        assert block.get("periodic_stats") is False
        assert periodic_stats.enabled() is False

        resp = await client.get("/api/periodic-tasks", headers=BEARER)
        assert (await resp.json())["enabled"] is False

    try:
        _with_client(body)
    finally:
        periodic_stats.set_enabled(True)


def test_put_rejects_a_non_boolean(home):
    async def body(client):
        for value in (1, "false", None):
            resp = await client.put(
                "/api/periodic-tasks-setting", json={"enabled": value}, headers=BEARER)
            assert resp.status == 400
        resp = await client.put("/api/periodic-tasks-setting", json={}, headers=BEARER)
        assert resp.status == 400
        block = store.load().get("daemon") or {}
        assert "periodic_stats" not in block

    _with_client(body)
