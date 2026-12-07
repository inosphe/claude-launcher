"""heap_census: the daemon's self-measurement of which structures hold the heap
(claunch-lrt95.5)."""

from __future__ import annotations

import asyncio
import logging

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
    # KEYED become '*', and the walk samples SAMPLE of them.
    assert top["path"] == "manager._sessions[*].history"
    assert top["type"] == "list"
    assert top["count"] == heap_census.SAMPLE
    assert top["len"] == heap_census.SAMPLE * 500


def test_a_huge_container_costs_one_len_and_a_sample():
    big = list(range(1_000_000))
    result = heap_census.census([("big", big)], max_visits=10_000)
    row = next(r for r in result["rows"] if r["path"] == "big")
    assert row["len"] == 1_000_000
    # Ints are leaves: the walk visits the list itself and nothing else.
    assert result["visits"] == 1
    assert row["bytes"] > 1_000_000 * 20


def test_the_walk_stops_at_max_visits_and_says_so():
    nested = [[i] for i in range(1000)]
    result = heap_census.census([("n", nested)], max_visits=10, sample=1000)
    assert result["visits"] == 10
    assert result["truncated"] is True


def test_modules_reached_through_attributes_are_not_walked():
    class Holder:
        pass

    h = Holder()
    h.mod = logging  # a module seen from an object: opaque
    result = heap_census.census([("h", h)])
    assert not any(r["path"].startswith("h.mod.") for r in result["rows"])


def test_the_log_line_carries_rss_and_the_top_rows():
    result = heap_census.census([("manager", _Manager())])
    line = heap_census.format_line(result, {"VmRSS": 2048 * 1024})
    assert line.startswith("heap census: VmRSS=2048MB visits=")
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
