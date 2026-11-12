"""The event loop lag monitor behind the page's latency badge (claunch-y9ax9)."""

from __future__ import annotations

import asyncio
import time

from claude_launcher.daemon.loop_lag import LoopLag


def test_nothing_is_claimed_before_the_first_wake_up():
    assert LoopLag().snapshot() == {"lag_ms": None, "max_ms": None, "window_s": 30.0}


def test_the_worst_delay_is_kept_for_the_window_and_then_dropped():
    lag = LoopLag(window=10.0)
    lag.record(100.0, 0.002)
    lag.record(101.0, 0.450)
    lag.record(102.0, 0.001)
    assert lag.snapshot() == {"lag_ms": 1.0, "max_ms": 450.0, "window_s": 10.0}
    lag.record(111.5, 0.003)  # 101.0 is now more than 10s old
    assert lag.snapshot()["max_ms"] == 3.0


def test_a_blocking_call_on_the_loop_shows_up_as_lag():
    async def go():
        lag = LoopLag(interval=0.01)
        lag.start()
        try:
            await asyncio.sleep(0.05)
            time.sleep(0.2)  # a synchronous stretch holding the loop
            await asyncio.sleep(0.05)
            return lag.snapshot()
        finally:
            await lag.stop()

    snap = asyncio.run(go())
    assert snap["max_ms"] >= 150.0


def test_a_wake_up_at_or_over_the_threshold_is_written_to_the_log(caplog):
    lag = LoopLag(log_threshold=1.0)
    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        lag.record(100.0, 0.999)
        assert not caplog.records
        lag.record(101.0, 2.5)
    assert len(caplog.records) == 1
    assert "event loop stalled" in caplog.text and "2.500s" in caplog.text


def test_a_zero_threshold_turns_the_log_off(caplog):
    lag = LoopLag(log_threshold=0)
    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        lag.record(100.0, 30.0)
    assert not caplog.records


# --- what held the loop: the stall sampler (claunch-1o4bz) -----------------

from claude_launcher.daemon.loop_lag import StallSampler, frame_stack


def _hold_the_loop_for_test(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:  # CPU work, as the live stalls were
        pass


def test_a_stall_is_reported_with_the_function_that_held_the_loop(caplog):
    async def go(lag):
        lag.start()
        try:
            await asyncio.sleep(0.1)
            _hold_the_loop_for_test(0.6)
            await asyncio.sleep(0.2)  # the stall ends; the sampler reports
        finally:
            await lag.stop()

    lag = LoopLag(interval=0.02, log_threshold=0.2)
    lag.sampler.sample_interval = 0.02
    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        asyncio.run(go(lag))
    reports = lag.sampler.recent()
    assert len(reports) == 1, reports
    report = reports[0]
    assert report["stalled_s"] >= 0.3
    assert report["samples"] >= 5
    top = report["stacks"][0]["frames"]
    assert "_hold_the_loop_for_test" in top[0] or "_hold_the_loop_for_test" in top[1]
    assert any("tests/test_loop_lag.py" in f or "test_loop_lag.py" in f for f in top)
    assert "event loop stall stacks" in caplog.text
    assert "_hold_the_loop_for_test" in caplog.text


def test_a_healthy_loop_is_never_sampled():
    calls = []

    def frames():
        calls.append(1)
        return {}

    async def go():
        lag = LoopLag(interval=0.01, log_threshold=0.2)
        lag.sampler._frames = frames
        lag.sampler.sample_interval = 0.01
        lag.start()
        try:
            await asyncio.sleep(0.3)
        finally:
            await lag.stop()
        return lag

    lag = asyncio.run(go())
    assert calls == []
    assert lag.sampler.recent() == []


def test_the_sampler_is_off_with_the_log_or_when_asked():
    assert LoopLag(log_threshold=0).sampler is None
    assert LoopLag(log_threshold=1.0, sample_stalls=False).sampler is None
    assert LoopLag(log_threshold=1.0).sampler is not None


def test_a_report_counts_stacks_most_frequent_first(caplog):
    import collections

    sampler = StallSampler(threshold=1.0, interval=0.1)
    counts = collections.Counter({("a.py:1 hot", "b.py:2 caller"): 8, ("c.py:3 cold",): 2})
    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        entry = sampler.report(2.5, 10, counts)
    assert entry["stalled_s"] == 2.5 and entry["samples"] == 10
    assert [s["count"] for s in entry["stacks"]] == [8, 2]
    assert "8/10 (80%)" in caplog.text and "a.py:1 hot" in caplog.text


def test_frame_stack_is_innermost_first_and_bounded():
    import sys

    def inner():
        return frame_stack(sys._getframe(), depth=2)

    stack = inner()
    assert len(stack) == 2
    assert stack[0].endswith(" inner")
    assert "test_frame_stack_is_innermost_first_and_bounded" in stack[1]


def test_a_stall_sampled_from_half_the_threshold_but_ending_short_is_dropped():
    async def go(lag):
        lag.start()
        try:
            await asyncio.sleep(0.1)
            _hold_the_loop_for_test(0.3)  # past half of 0.4, short of 0.4
            await asyncio.sleep(0.2)
        finally:
            await lag.stop()

    lag = LoopLag(interval=0.02, log_threshold=0.4)
    lag.sampler.sample_interval = 0.02
    asyncio.run(go(lag))
    assert lag.sampler.recent() == []
