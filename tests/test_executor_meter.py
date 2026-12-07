"""CPU of the daemon's thread pools by job and submitter (claunch-t7d3w)."""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
import time

import pytest

from claude_launcher.daemon import executor_meter, loop_occupancy, pools


@pytest.fixture(autouse=True)
def _fresh_pools(monkeypatch):
    monkeypatch.delenv(executor_meter.ENV, raising=False)
    executor_meter._METERS.clear()
    yield
    pools.shutdown()
    executor_meter._METERS.clear()


def _burn(seconds: float) -> int:
    """Spend about ``seconds`` of this thread's CPU."""
    end = time.thread_time() + seconds
    n = 0
    while time.thread_time() < end:
        n += 1
    return n


def shared_helper(seconds: float) -> str:
    """One callable two submitters hand to the pool."""
    _burn(seconds)
    return threading.current_thread().name


async def handler_a():
    return await asyncio.to_thread(shared_helper, 0.02)


async def handler_b():
    return await pools.background(shared_helper, 0.01)


def _rows(snap, pool):
    return {(r["target"], r["via"]): r for r in snap["pools"][pool]["rows"]}


def test_jobs_are_counted_by_what_ran_and_who_submitted_it():
    async def main():
        pools.install(asyncio.get_running_loop(), {})
        for _ in range(3):
            await handler_a()
        await handler_b()
        await asyncio.get_running_loop().run_in_executor(None, functools.partial(_burn, 0.005))
        await asyncio.to_thread(lambda: _burn(0.001))

    asyncio.run(main())
    snap = executor_meter.snapshot(limit=None)
    assert snap["enabled"] is True
    inter = _rows(snap, "interactive")
    back = _rows(snap, "background")

    a = inter[("test_executor_meter.shared_helper", "test_executor_meter.handler_a")]
    assert a["calls"] == 3 and a["errors"] == 0
    # Three jobs of ~20 ms CPU each: the thread's own CPU, not wall time.
    assert 0.05 <= a["cpu_s"] <= 0.5
    assert a["wall_s"] >= a["cpu_s"] * 0.9
    assert a["wait_s"] >= 0.0

    b = back[("test_executor_meter.shared_helper", "test_executor_meter.handler_b")]
    assert b["calls"] == 1

    # functools.partial handed to run_in_executor is unwrapped to its function.
    assert ("test_executor_meter._burn", "test_executor_meter.test_jobs_are_counted_by_what_ran_and_who_submitted_it.<locals>.main") in inter
    # A lambda is named with its line, so two lambdas of one function differ.
    lambdas = [k for k in inter if "<lambda>" in k[0]]
    assert len(lambdas) == 1 and lambdas[0][0].rsplit(":", 1)[1].isdigit()


def test_one_helper_called_by_two_handlers_is_two_rows():
    async def main():
        pools.install(asyncio.get_running_loop(), {})
        await handler_a()
        await asyncio.to_thread(shared_helper, 0.001)

    asyncio.run(main())
    inter = _rows(executor_meter.snapshot(limit=None), "interactive")
    vias = sorted(v for t, v in inter if t == "test_executor_meter.shared_helper")
    assert vias == [
        "test_executor_meter.handler_a",
        "test_executor_meter.test_one_helper_called_by_two_handlers_is_two_rows.<locals>.main",
    ]


def test_metering_keeps_results_exceptions_and_context():
    import contextvars

    var = contextvars.ContextVar("var", default="unset")

    def boom():
        raise ValueError("no")

    async def main():
        pools.install(asyncio.get_running_loop(), {})
        var.set("set")
        got = await asyncio.to_thread(var.get)
        back = await pools.background(var.get)
        with pytest.raises(ValueError):
            await asyncio.to_thread(boom)
        return got, back

    assert asyncio.run(main()) == ("set", "set")
    inter = _rows(executor_meter.snapshot(limit=None), "interactive")
    failed = [r for (t, _), r in inter.items() if t.endswith("boom")]
    assert len(failed) == 1 and failed[0]["errors"] == 1 and failed[0]["calls"] == 1


def test_coverage_is_a_share_of_the_pools_own_threads():
    async def main():
        pools.install(asyncio.get_running_loop(), {"thread_pool_interactive": 2})
        for _ in range(4):
            await asyncio.to_thread(_burn, 0.03)

    asyncio.run(main())
    inter = executor_meter.snapshot()["pools"]["interactive"]
    if inter["pool_thread_cpu_s"] is None:
        pytest.skip("no /proc/self/task on this platform")
    # The pool threads did little but these jobs, so most of their CPU is named.
    assert inter["attributed_cpu_s"] <= inter["pool_thread_cpu_s"] + 0.02
    assert inter["coverage_of_pool_threads"] >= 0.5
    assert "not of the process" in executor_meter.NOTE


def test_take_window_reports_only_what_ran_since_the_last_window():
    meter = executor_meter.ExecutorMeter("p", thread_cpu=lambda tid: None)
    meter.record("t1", "v", 1.0, 2.0, 0.1, False)
    first = meter.take_window()
    assert first["calls"] == 1 and first["attributed_cpu_s"] == 1.0
    assert first["pool_thread_cpu_s"] is None and first["coverage_of_pool_threads"] is None
    meter.record("t1", "v", 0.5, 0.5, 0.0, True)
    meter.record("t2", "v", 0.25, 0.25, 0.0, False)
    second = meter.take_window()
    rows = {r["target"]: r for r in second["rows"]}
    assert rows["t1"]["calls"] == 1 and rows["t1"]["errors"] == 1
    assert rows["t1"]["cpu_s"] == 0.5 and rows["t2"]["cpu_s"] == 0.25
    assert second["rows"][0]["target"] == "t1"  # ordered by CPU
    assert meter.last_window() == second
    # The cumulative summary still holds all of it.
    assert meter.summary()["calls"] == 3
    assert {"started_at", "window_s"} <= set(second)


def test_off_switch_leaves_plain_pools_and_nothing_counted(monkeypatch):
    monkeypatch.setenv(executor_meter.ENV, "0")

    async def main():
        pools.install(asyncio.get_running_loop(), {})
        await asyncio.to_thread(_burn, 0.001)
        return type(asyncio.get_running_loop()._default_executor)

    assert asyncio.run(main()) is executor_meter.ThreadPoolExecutor
    snap = executor_meter.snapshot()
    assert snap["enabled"] is False and snap["pools"] == {}
    assert executor_meter.take_windows() is None


def test_loop_occupancy_window_logs_the_pool_rows(caplog):
    meter = executor_meter.ExecutorMeter("interactive", thread_cpu=lambda tid: None)
    executor_meter._METERS["interactive"] = meter
    meter.record("daemon.api.build", "daemon.api.h_sessions", 0.7, 0.9, 0.0, False)
    occ = loop_occupancy.LoopOccupancy(
        enabled=True, poke=lambda: None, cpu_reader=lambda: None,
        executor_window=executor_meter.take_windows)
    occ._counts["daemon/api.py:h"] += 5
    with caplog.at_level(logging.INFO, logger="claunch.daemon.loop_occupancy"):
        entry = occ.report()
    assert entry["executor"]["interactive"]["calls"] == 1
    text = caplog.text
    assert "executor interactive: calls=1" in text
    assert "not the process" in text
    assert "daemon.api.build  via daemon.api.h_sessions" in text


def test_the_endpoint_answers_the_snapshot():
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api

    meter = executor_meter.ExecutorMeter("background", thread_cpu=lambda tid: None)
    executor_meter._METERS["background"] = meter
    for i in range(3):
        meter.record(f"t{i}", "v", float(i), float(i), 0.0, False)

    async def main():
        app = web.Application()
        app.router.add_get("/api/daemon/executor", api.h_daemon_executor)
        async with TestClient(TestServer(app)) as client:
            ok = await (await client.get("/api/daemon/executor?limit=2")).json()
            bad = await client.get("/api/daemon/executor?limit=x")
            return ok, bad.status

    body, bad = asyncio.run(main())
    assert bad == 400
    pool = body["pools"]["background"]
    assert [r["target"] for r in pool["rows"]] == ["t2", "t1"]
    assert pool["rows_total"] == 3 and pool["calls"] == 3
    assert {"started_at", "window_s", "pool_thread_cpu_s", "coverage_of_pool_threads"} <= set(pool)
    assert body["last_window"] == {"background": None}
    # The rail's owed rows ride along (claunch-lrt95.14.1.2).
    assert body["rail_owed"]["owed"] == 0
    assert {"filled_at", "drained_at", "peak", "polls", "added"} <= set(body["rail_owed"])
    # No loop-lag meter on this app: the GC totals read null (claunch-lrt95.20).
    assert body["gc"] is None


def test_the_executor_answer_carries_the_gc_lifetime_totals():
    """``gc`` is the stall sampler's GcLog totals (claunch-lrt95.20)."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api
    from claude_launcher.daemon.loop_lag import LoopLag

    async def main():
        app = web.Application()
        app["loop_lag"] = LoopLag()
        app.router.add_get("/api/daemon/executor", api.h_daemon_executor)
        async with TestClient(TestServer(app)) as client:
            return await (await client.get("/api/daemon/executor")).json()

    gc_body = asyncio.run(main())["gc"]
    assert gc_body["collections"] == 0 and gc_body["long_threshold_s"] == 1.0
    assert {"since", "seconds", "by_generation", "collected", "uncollectable",
            "long", "max", "last_long", "count_now", "threshold"} <= set(gc_body)



def test_a_job_across_a_window_edge_reads_above_one_and_is_counted_in_flight():
    """A job's CPU lands in the window it ends in, so that window may read > 1."""
    cpu = {"t": 0.0}
    meter = executor_meter.ExecutorMeter("p", thread_cpu=lambda tid: cpu["t"])
    worker = threading.Thread(target=lambda: None)
    worker.start()
    worker.join()
    meter._threads = lambda: (worker,)
    started, release = threading.Event(), threading.Event()

    def long_job():
        started.set()
        release.wait(5)

    runner = threading.Thread(target=meter.run, args=(long_job, (), {}, "v", time.perf_counter()))
    runner.start()
    assert started.wait(5)
    cpu["t"] = 1.0  # the pool threads spent 1 s, all of it in the running job
    first = meter.take_window()
    assert first["in_flight"] == 1 and first["oldest_in_flight_s"] >= 0.0
    assert first["attributed_cpu_s"] == 0.0 and first["coverage_of_pool_threads"] == 0.0
    release.set()
    runner.join(5)
    # The job's own CPU is tiny here, so stand in a 1.5 s job ending in this window.
    meter.record("long", "v", 1.5, 2.0, 0.0, False)
    cpu["t"] = 1.5
    second = meter.take_window()
    assert second["in_flight"] == 0 and second["oldest_in_flight_s"] is None
    assert second["coverage_of_pool_threads"] > 1.0  # not capped
    assert all("max_wall_s_since_start" in r and "max_wall_s" not in r for r in second["rows"])
    assert "max_wall_s" in meter.summary()["rows"][0]


def test_a_thread_set_changing_while_read_is_retried_then_left_unknown():
    meter = executor_meter.ExecutorMeter("p", thread_cpu=lambda tid: 2.0)
    worker = threading.current_thread()
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Set changed size during iteration")
        return (worker,)

    meter._threads = flaky
    assert meter.pool_thread_cpu() == 2.0 and calls["n"] == 2

    def broken():
        raise RuntimeError("Set changed size during iteration")

    meter._threads = broken
    assert meter.pool_thread_cpu() is None
    assert meter.summary()["pool_thread_cpu_s"] is None


def test_the_longest_queue_wait_is_kept_for_the_pool_and_the_window():
    """The rows sum a target's queue waits; whether one job waited long is
    the pool's ``max_wait_s`` (claunch-lrt95.6), since the meter was made in
    the summary and within the window in a window."""
    meter = executor_meter.ExecutorMeter("p", thread_cpu=lambda tid: None)
    meter.record("t1", "v", 0.1, 0.1, 2.5, False)
    meter.record("t2", "v", 0.1, 0.1, 0.25, False)
    first = meter.take_window()
    assert first["max_wait_s"] == 2.5
    meter.record("t1", "v", 0.1, 0.1, 0.5, False)
    second = meter.take_window()
    assert second["max_wait_s"] == 0.5
    assert meter.summary()["max_wait_s"] == 2.5
    assert "max_wait=0.50s" in executor_meter.window_lines({"p": second})[0]


def test_the_cflow_watch_store_thread_is_metered_under_its_name():
    """Its queue waits show in ``/api/daemon/executor`` (claunch-lrt95.6.1)."""
    async def main():
        pools.install(asyncio.get_running_loop(), {})
        return await pools.on(pools.cflow_watch_store(),
                              lambda: threading.current_thread().name)

    name = asyncio.run(main())
    assert name.startswith(pools.CFLOW_WATCH_STORE)
    pool = executor_meter.snapshot(limit=None)["pools"][pools.CFLOW_WATCH_STORE]
    assert pool["calls"] == 1 and "max_wait_s" in pool


def test_the_loops_ledger_thread_is_metered_under_its_name():
    """The mesh's ledger writes wait here; their queue waits show in
    ``/api/daemon/executor`` (claunch-lrt95.6.1.1)."""
    async def main():
        pools.install(asyncio.get_running_loop(), {})
        return await pools.on(pools.loops_ledger(),
                              lambda: threading.current_thread().name)

    name = asyncio.run(main())
    assert name.startswith(pools.LOOPS_LEDGER)
    pool = executor_meter.snapshot(limit=None)["pools"][pools.LOOPS_LEDGER]
    assert pool["calls"] == 1 and "max_wait_s" in pool
