"""heap_census: the daemon's self-measurement of which structures hold the heap
(claunch-lrt95.5)."""

from __future__ import annotations

import asyncio
import logging
import sys

from claude_launcher.daemon import heap_census


class _Session:
    def __init__(self, n: int) -> None:
        self.history = [f"line {i}" * 4 for i in range(n)]
        self.name = "s"


class _Manager:
    def __init__(self) -> None:
        self._sessions = {f"s{i}": _Session(500) for i in range(200)}
        self.small = {"a": 1}


def test_the_largest_structure_is_named_by_its_path():
    result = heap_census.census([("manager", _Manager())])
    top = result["rows"][0]
    # 200 sessions' histories fold into one row: keys of a dict longer than
    # KEYED become '*'. The walk samples SAMPLE of them and scales the row
    # back up to all 200.
    assert top["path"] == "manager._sessions[*].history"
    assert top["type"] == "list"
    assert top["count"] == 200
    assert top["len"] == 200 * 500


def test_many_small_children_outrank_one_flat_list():
    """A keyed collection that grows by entries is not hidden behind its
    sample: 2,000 sessions x 300 lines (600k strings) outrank a flat list of
    200k strings."""
    many = {f"s{i}": _Session(300) for i in range(2000)}
    flat = [f"line {i}" * 4 for i in range(200_000)]
    rows = heap_census.census([("mgr", many), ("flat", flat)])["rows"]
    top = rows[0]
    assert top["path"] == "mgr[*].history"
    assert top["count"] == 2000
    flat_row = next(r for r in rows if r["path"] == "flat")
    assert top["bytes"] > 2 * flat_row["bytes"]


def test_a_huge_container_of_leaves_is_one_visit():
    big = list(range(1_000_000))
    result = heap_census.census([("big", big)], max_visits=10_000)
    row = next(r for r in result["rows"] if r["path"] == "big")
    assert row["len"] == 1_000_000
    # Ints are leaves: the walk visits the list itself and nothing else.
    assert result["visits"] == 1
    assert row["bytes"] > 1_000_000 * 20


def _shallow(container) -> int:
    values = container.values() if isinstance(container, dict) else container
    return sys.getsizeof(container) + sum(sys.getsizeof(v) for v in values)


def test_insertion_order_does_not_inflate_a_large_container():
    """The live daemon's keyword postings put the most frequent terms first,
    and a census that sized the first 64 entries read the index as 1.17 TB
    against a 10 GB process (claunch-lrt95.5.1). A large container's own row
    is the exact sum of its elements' sizes, whatever their order."""
    skewed = {i: list(range(10_000)) if i < 64 else [] for i in range(100_000)}
    rows = heap_census.census([("postings", skewed)])["rows"]
    row = next(r for r in rows if r["path"] == "postings")
    truth = _shallow(skewed)
    assert truth * 0.9 <= row["bytes"] <= truth * 1.1
    # Its children are sampled evenly across the container, not from its
    # head: the 64 big lists at the front are not scaled up to 100,000.
    child = next(r for r in rows if r["path"] == "postings[*]")
    assert child["count"] == 100_000
    children_truth = sum(_shallow(v) for v in skewed.values())
    assert child["bytes"] <= children_truth * 4
    # The log line tells the measured row from the scaled one.
    assert row["estimated"] is False and child["estimated"] is True
    line = heap_census.format_line({"rows": rows, "visits": 0, "truncated": False,
                                    "seconds": 0.0}, {})
    assert "postings dict n=100000 x1 " in line
    assert "postings[*] list " in line and " est 1/1562" in line
    assert line.count(" est 1/") == 1


def test_a_dict_of_distinct_services_is_not_scaled():
    """``app._state`` holds ~130 distinct services. Sampling 64 of them and
    scaling by 130/64 doubled every service's row ("x2") in the live census;
    a container this short is walked element by element."""

    class Service:
        def __init__(self, big: bool) -> None:
            self.index = [{"k": i} for i in range(1000)] if big else []

    state = {f"svc{i}": Service(i == 100) for i in range(130)}
    rows = heap_census.census([("app", state)])["rows"]
    index = next(r for r in rows if r["path"] == "app[*].index[*]")
    assert index["count"] == 1000
    lists = next(r for r in rows if r["path"] == "app[*].index")
    assert lists["count"] == 130


def test_the_walk_stops_at_max_visits_and_says_so():
    nested = [[i] for i in range(1000)]
    result = heap_census.census([("n", nested)], max_visits=10, sample=1000)
    assert result["visits"] == 10
    assert result["truncated"] is True


def test_leaves_are_never_queued():
    """Elements that are leaves cost no visit and no path string: a dict of
    100k str -> str and a list of ints are one visit each."""
    result = heap_census.census([("d", {f"k{i}": "v" for i in range(100_000)}),
                                 ("l", list(range(100_000)))])
    assert result["visits"] == 2
    assert result["truncated"] is False


def test_modules_reached_through_attributes_are_not_walked():
    class Holder:
        pass

    h = Holder()
    h.mod = logging  # a module seen from an object: opaque
    result = heap_census.census([("h", h)])
    assert not any(r["path"].startswith("h.mod.") for r in result["rows"])


def test_the_log_line_carries_rss_and_the_top_rows():
    result = heap_census.census([("manager", _Manager())])
    line = heap_census.format_line(result, {"VmRSS": 2048 * 1024},
                                   rss_after={"VmRSS": 2100 * 1024})
    assert line.startswith("heap census: VmRSS=2048MB rss_after=2100MB visits=")
    assert "manager._sessions[*].history list" in line


def test_the_clock_measures_off_the_loop_and_logs_one_line(caplog):
    seen = {}

    def roots():
        import threading

        seen["thread"] = threading.current_thread().name
        return [("manager", _Manager())]

    async def run():
        clock = heap_census.HeapCensusClock(roots, interval=3600, first_delay=0)
        clock.start()
        for _ in range(200):
            await asyncio.sleep(0.02)
            if clock.last:
                break
        await clock.shutdown()
        return clock.last

    with caplog.at_level(logging.INFO, logger="claunch.daemon.heap_census"):
        line = asyncio.run(run())
    assert seen["thread"] == "heap-census"
    assert line and "manager._sessions[*].history" in line
    assert any("heap census:" in r.getMessage() for r in caplog.records)


class _ResizedWhileRead(dict):
    """A dict another thread resizes while the walk reads it."""

    def items(self):
        raise RuntimeError("dictionary changed size during iteration")


def test_a_container_resized_mid_walk_is_skipped_and_counted():
    roots = [("ok", {"a": [1, 2, 3]}), ("moving", _ResizedWhileRead(x=1))]
    result = heap_census.census(roots)
    assert result["skipped"] == 1
    assert any(r["path"] == "ok[a]" for r in result["rows"])
    assert not any(r["path"].startswith("moving") for r in result["rows"])
    line = heap_census.format_line(result, {})
    assert " skipped=1 " in line and " secs=" in line and " visits=" in line


def test_a_class_getattr_never_runs_from_the_walk():
    calls = []

    class Lazy:
        def __getattr__(self, name):
            calls.append(name)
            raise AttributeError(name)

    heap_census.census([("lazy", Lazy())])
    assert calls == []


def test_the_clock_skips_its_pass_while_turned_off():
    passes = []

    async def run():
        clock = heap_census.HeapCensusClock(lambda: passes.append(1) or [],
                                            interval=0.01, first_delay=0)
        heap_census.set_enabled(False)
        try:
            clock.start()
            await asyncio.sleep(0.2)
        finally:
            await clock.shutdown()
            heap_census.set_enabled(True)

    asyncio.run(run())
    assert passes == []


def test_the_setting_is_saved_and_applied_live(home):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher import store
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    bearer = {"Authorization": "Bearer sekrit"}
    assert store.DAEMON_DEFAULTS["heap_census"] is True

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/heap-census-setting", headers=bearer)
            data = await resp.json()
            assert data["enabled"] is True and data["default"] is True
            resp = await client.put("/api/heap-census-setting",
                                    json={"enabled": False}, headers=bearer)
            assert resp.status == 200
            data = await resp.json()
            assert data["enabled"] is False and data["running"] is False
            assert (store.load().get("daemon") or {}).get("heap_census") is False
            assert heap_census.enabled() is False
            resp = await client.put("/api/heap-census-setting",
                                    json={"enabled": "no"}, headers=bearer)
            assert resp.status == 400
        finally:
            await mgr.shutdown_all()
            await client.close()

    try:
        asyncio.run(run())
    finally:
        heap_census.set_enabled(True)
