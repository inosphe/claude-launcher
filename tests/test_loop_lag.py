"""The event loop lag monitor behind the page's latency badge (claunch-y9ax9)."""

from __future__ import annotations

import asyncio
import time

import pytest

from claude_launcher.daemon.loop_lag import LoopLag, SAMPLE_FROM, can_sample

#: The stall sampler needs SIGPROF and signal.pthread_kill, which Windows does
#: not have; there LoopLag.start() turns the sampler off (claunch-5xqhd.2.1.1).
#: The condition is the module's own can_sample() so the skip and the product's
#: off switch cannot disagree. Collection runs on the main thread, so only the
#: platform half of can_sample() can answer here; on POSIX it is None and
#: nothing is skipped.
_WHY_NO_SAMPLER = can_sample()
needs_sampler = pytest.mark.skipif(
    _WHY_NO_SAMPLER is not None,
    reason=f"stall sampler unavailable: {_WHY_NO_SAMPLER}",
)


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


def test_stall_log_reports_queue_sizes_after_the_wake_up(caplog):
    async def go():
        loop = asyncio.get_running_loop()
        # The loop's own callbacks are counted before the test adds one of
        # each: Windows' ProactorEventLoop.run_forever() keeps one
        # call_soon(self._loop_self_reading) in the ready queue
        # (asyncio/windows_events.py), the selector loop keeps none.
        base_scheduled = len(loop._scheduled)
        base_ready = len(loop._ready)
        timer = loop.call_later(60, lambda: None)
        ready = loop.call_soon(lambda: None)
        try:
            LoopLag(log_threshold=1.0, sample_stalls=False).record(100.0, 2.0)
        finally:
            timer.cancel()
            ready.cancel()
        return base_scheduled + 1, base_ready + 1

    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        scheduled, ready = asyncio.run(go())
    assert (
        f"event loop queues after stall: scheduled={scheduled} ready={ready}"
        in caplog.text
    )


def test_the_stall_log_says_whose_callbacks_fill_the_ready_queue(caplog):
    """The count says how long the next pass is; the census says who fills it.

    The incident behind claunch-47edk had ``ready`` stuck near 2,600 with no
    line naming its callers, so there was no way to start from the log. This
    test pins the attribution: a Task's step is reported under its coroutine's
    name, and a plain ``call_soon`` under the function's. Deleting the census
    call (back to the count alone) leaves the count assertion above green and
    fails this one, which is why it is separate.
    """
    async def a_named_coroutine():
        await asyncio.sleep(0)

    async def go():
        loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(a_named_coroutine())
        await asyncio.sleep(0)          # let the task queue its first step
        handle = loop.call_soon(lambda: None)
        try:
            LoopLag(log_threshold=1.0, sample_stalls=False).record(100.0, 2.0)
        finally:
            handle.cancel()
            await task

    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        asyncio.run(go())
    line = next(
        (r.getMessage() for r in caplog.records
         if r.getMessage().startswith("event loop ready queue holds:")),
        "",
    )
    assert "a_named_coroutine=" in line, line
    assert "<lambda>=" in line, line


def test_the_census_counts_same_named_callbacks_together():
    """The census is a frequency table, so repeats are one row with a count.

    The cap is NOT tested here: it lives in the log line ``record()`` writes,
    and a test of this method's return would pass whether or not that line
    truncates (claunch-47edk, found in review). ``TOP_READY`` is read from
    the module rather than imported at module import time so a build without
    the census fails on ``_ready_census`` -- the behaviour this pins --
    instead of on an ImportError for the constant.
    """
    from claude_launcher.daemon import loop_lag as loop_lag_mod
    top_ready = getattr(loop_lag_mod, "TOP_READY", 8)

    async def filler():
        await asyncio.sleep(0)

    async def go():
        loop = asyncio.get_running_loop()
        tasks = [asyncio.ensure_future(filler()) for _ in range(top_ready + 5)]
        await asyncio.sleep(0)
        try:
            return LoopLag()._ready_census(loop)   # AttributeError before the fix
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return []

    census = asyncio.run(go())
    assert census, "the census saw no ready callbacks at all"
    # Every filler task runs the same coroutine, so they are ONE row.
    assert len(census) == 1, census
    name, count = census[0]
    assert name.endswith("filler"), census
    assert count >= top_ready + 5, census


def _queued(loop, recipe):
    """Ready ``call_soon`` handles, ``recipe`` saying how many of each name.

    Distinct names are what the census counts: N callbacks of one function
    collapse to a single row, so a test that queues one name repeatedly cannot
    reach an ordering axis at all. That is how the first two versions of these
    tests passed without measuring anything (claunch-47edk, twice over). Each
    recipe below also lists its names out of the order it expects, so a census
    that merely preserved insertion order would fail it.
    """
    handles = []
    for name, times in recipe:
        for _ in range(times):
            def callback():
                pass
            callback.__qualname__ = name
            handles.append(loop.call_soon(callback))
    return handles


def _census_rows(census, ours):
    """``census`` restricted to the names in ``ours``, order preserved.

    The one place the narrowing lives, so a test that names it is testing the
    code that ships. Callers pass the names they queued; foreign rows drop out.
    """
    return [row for row in census if row[0] in ours]


def _census_of_recipe(recipe):
    """The census rows for ``recipe``'s names, and nothing else's.

    The ready queue is shared. Windows' ProactorEventLoop keeps a
    ``call_soon(self._loop_self_reading)`` ready during ``run_forever()``
    (``asyncio/windows_events.py``), and this file already subtracts that same
    row as ``base_ready`` in
    ``test_stall_log_reports_queue_sizes_after_the_wake_up``. Such a row is a
    legitimate census entry, so comparing the whole census to the expected list
    would fail on a correct implementation wherever one is present -- a false
    red. These tests therefore compare only the rows for the names they queued;
    a foreign row is not theirs to judge (claunch-47edk, found in review four).

    Dropping foreign rows cannot hide a fault in what is left: the census is one
    row per name, so every queued name contributes exactly one row, and the
    expected list names each of them. A dropped row, a wrong count and a wrong
    order all still fail.
    """
    ours = {name for name, _ in recipe}

    async def go():
        loop = asyncio.get_running_loop()
        handles = _queued(loop, recipe)
        try:
            census = LoopLag()._ready_census(loop)
        finally:
            for handle in handles:
                handle.cancel()
        return _census_rows(census, ours), census

    return asyncio.run(go())


def test_the_census_ranks_by_count():
    """Most frequent first, on a queue whose counts actually differ.

    The input is the assertion's premise: three distinct counts, so the count
    axis is not a no-op. The expected list is compared whole rather than by an
    ordering property, because an ordering comparison stays true for any input
    whose counts all happen to be equal -- which is exactly the state a
    degenerated recipe produces (claunch-47edk, found in review twice). For why
    the comparison covers only this test's names, see ``_census_of_recipe``.
    """
    recipe = (("cold", 1), ("hot", 3), ("warm", 2))
    rows, census = _census_of_recipe(recipe)
    expected = [("hot", 3), ("warm", 2), ("cold", 1)]
    assert rows == expected, (
        f"count order wrong, or the input degenerated: {rows}\n"
        f"  counts={[c for _, c in rows]} (want 3, 2, 1 and no tie)\n"
        f"  (whole census for context: {census})"
    )


def test_the_census_breaks_ties_by_name():
    """Ties break by name, on a queue whose counts are all equal.

    Every count is 2 on purpose: that makes the count axis a no-op, so the only
    order this census can get wrong is the tie break. A table ordered by dict
    insertion would print a different line for the same queue from one wake-up
    to the next, which is the one thing an operator comparing two incidents
    cannot have. The recipe lists its names out of alphabetical order so an
    insertion-ordered census fails here too. For why the comparison covers only
    this test's names, see ``_census_of_recipe``.
    """
    recipe = (("gamma", 2), ("alpha", 2), ("beta", 2))
    rows, census = _census_of_recipe(recipe)
    expected = [("alpha", 2), ("beta", 2), ("gamma", 2)]
    assert rows == expected, (
        f"tie break wrong, or the input degenerated: {rows}\n"
        f"  names={[n for n, _ in rows]} (want alphabetical within one count)\n"
        f"  (whole census for context: {census})"
    )


@pytest.mark.parametrize("foreign_name", ["_loop_self_reading", "aaa_foreign"])
def test_a_foreign_ready_row_does_not_fail_the_ordering_tests(foreign_name):
    """A ready callback this suite did not queue must not turn the tests red.

    This is the regression for the false red that made the two tests above
    compare only their own names: with a whole-census comparison they failed on
    a correct implementation whenever a foreign row was present, and a mutation
    could not reveal that because the mutant broke the same way
    (claunch-47edk, found in review four).

    Two names, and both matter. ``_loop_self_reading`` is the row Windows'
    ProactorEventLoop actually keeps ready. ``aaa_foreign`` sorts ahead of every
    recipe name, so if the comparison ever went back to the whole census the
    ordering tests would fail on position rather than only on an extra row --
    that is the shape the live one has. ``loop._ready`` is seeded directly here
    because a real foreign handle cannot be produced on the selector loop this
    suite runs on; the seeding is the point, not a workaround.
    """
    expected = [("hot", 3), ("warm", 2), ("cold", 1)]

    async def go():
        loop = asyncio.get_running_loop()
        handles = _queued(loop, (("cold", 1), ("hot", 3), ("warm", 2)))

        def foreign():
            pass
        foreign.__qualname__ = foreign_name
        extra = loop.call_soon(foreign)
        try:
            census = LoopLag()._ready_census(loop)
        finally:
            extra.cancel()
            for handle in handles:
                handle.cancel()
        return census

    census = asyncio.run(go())
    assert any(name == foreign_name for name, _ in census), (
        f"the foreign row was not in the queue at all, so this proves nothing: "
        f"{census}")
    # Run the shipped helper, not a copy of its filter: a test that filtered
    # here itself would stay green if the helper lost its narrowing, which is
    # the same "the test does not reach the code it names" defect this file
    # has been about (claunch-47edk, review four).
    rows = _census_rows(census, {name for name, _ in expected})
    assert rows == expected, (
        f"a foreign ready row broke the ordering: {census}")


def _distinct_named_callbacks(loop, how_many):
    """``how_many`` ready ``call_soon`` handles, each with its own name.

    Distinct names matter: the census groups by name, so N callbacks of one
    function collapse to a single row and a truncation test written that way
    would pass without any truncation (claunch-47edk).
    """
    handles = []
    for i in range(how_many):
        def callback(i=i):
            pass
        callback.__qualname__ = f"distinct_{i}"
        handles.append(loop.call_soon(callback))
    return handles


def _census_entries(line):
    """The ``name=count`` entries of a census log line, in emitted order."""
    return [part for part in line.split(": ", 1)[1].split(", ") if part]


def test_the_stall_log_truncates_the_census_to_top_ready_rows(caplog):
    """The cap is in the line an operator reads, so the test reads that line.

    Deleting the ``[:TOP_READY]`` slice from ``record()`` leaves the census
    tests green -- the cap lives only there -- so this test is the one that
    fails when the truncation goes (claunch-47edk, found in review). It
    counts the ``name=count`` entries in the emitted line rather than the
    census's return, because the return is deliberately uncapped.

    Both the untruncated census and the line are read at the same wake-up, so
    the assertions below say what the count alone cannot: the input really was
    longer than the cap (otherwise ``== top_ready`` would be measuring the
    input, not the cap), the line is the census's leading rows in the same
    order (the cap drops from the end, it does not reorder), and no two line
    rows share a name (a row per name, so ``top_ready`` rows really are
    ``top_ready`` distinct callbacks).

    Nothing here assumes the ready queue held only this test's handles. It
    need not: Windows' ProactorEventLoop keeps a
    ``call_soon(self._loop_self_reading)`` ready during ``run_forever()``
    (``asyncio/windows_events.py``; this file's
    ``test_stall_log_reports_queue_sizes_after_the_wake_up`` subtracts the
    same thing as ``base_ready``). Such a row is simply one more name in the
    census -- it may take one of the ``top_ready`` rows and push one of ours
    off the end, which is correct truncation rather than a broken input. What
    would break the input is an untouched name count, and that is what the
    first assertion measures.
    """
    from claude_launcher.daemon import loop_lag as loop_lag_mod
    top_ready = getattr(loop_lag_mod, "TOP_READY", 8)
    spare = 4

    captured = {}

    async def go():
        loop = asyncio.get_running_loop()
        handles = _distinct_named_callbacks(loop, top_ready + spare)
        try:
            lag = LoopLag(log_threshold=1.0, sample_stalls=False)
            # One wake-up: record() logs the line AND the census it logged is
            # recomputed right here, from the same ready queue.
            lag.record(100.0, 2.0)
            captured["census"] = lag._ready_census(loop)
        finally:
            for handle in handles:
                handle.cancel()

    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        asyncio.run(go())
    line = next(
        (r.getMessage() for r in caplog.records
         if r.getMessage().startswith("event loop ready queue holds:")),
        "",
    )
    assert line, caplog.text
    entries = _census_entries(line)
    census = captured["census"]

    # The input really exceeds the cap, so the equality below measures the
    # cap rather than the number of callbacks this test happened to queue.
    assert len(census) > top_ready, f"input never reached the cap: {census}"
    assert len(entries) == top_ready, f"the cap should fill: {len(entries)}: {line}"
    # Leading rows, same order: the cap drops a suffix, it does not reorder.
    assert [e.split("=")[0] for e in entries] == [n for n, _ in census[:top_ready]], line
    # A row per name, so the counts are per callback name and not collapsed.
    names = [e.split("=")[0] for e in entries]
    assert len(set(names)) == len(names), line


# --- what held the loop: the stall sampler (claunch-1o4bz) -----------------

from claude_launcher.daemon.loop_lag import StallSampler, frame_stack


def _hold_the_loop_for_test(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:  # CPU work, as the live stalls were
        pass


@needs_sampler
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


@needs_sampler
def test_a_healthy_loop_is_never_sampled():
    calls = []

    def poke():
        calls.append(1)

    awake = []

    async def go():
        lag = LoopLag(interval=0.01, log_threshold=0.2)
        lag.sampler._poke = poke
        lag.sampler.sample_interval = 0.01
        lag.start()
        try:
            began = time.perf_counter()
            await asyncio.sleep(0.3)
            awake.append(time.perf_counter() - began)
        finally:
            await lag.stop()
        return lag

    lag = asyncio.run(go())
    # A process the OS descheduled is a stalled loop: the sampler poking after
    # the machine took the CPU away is correct behaviour, and no process can
    # assert otherwise on a loaded host. So the premise of this test -- the loop
    # woke on time -- is measured, not assumed.
    #
    # It has to be measured from outside LoopLag: when the loop never wakes,
    # LoopLag has no lag sample of its own to offer, and that is the case this
    # has to catch. And the bound is SAMPLE_FROM * threshold, not threshold: the
    # sampler starts poking at half the threshold and only drops the samples if
    # the stall ends short, so a deschedule between those two values pokes
    # without ever reaching `recent()`. A guard on the report threshold would
    # skip past that and leave `calls == []` able to fail on a correct product.
    #
    # The sweep failure that prompted this (claunch-sq0g4.2.1) logged
    # "event loop stall stacks: 0.296s" inside this sleep on a threshold of
    # 0.2s: the loop really was stalled and the sampler's report was right.
    overshoot = awake[0] - 0.3 if awake else float("inf")
    poking_from = lag.log_threshold * SAMPLE_FROM
    if overshoot >= poking_from:
        pytest.skip(
            f"the loop was not healthy: the 0.3s sleep took {awake[0]:.3f}s, "
            f"{overshoot * 1000:.0f} ms past its deadline at or over the "
            f"{poking_from * 1000:.0f} ms at which the sampler starts poking, so "
            "a poke here says nothing about the healthy case")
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


@needs_sampler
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


# --- the stack is read by the loop thread itself (claunch-1o4bz.2) ---------
#
# Reading the loop thread's frames from the sampler thread
# (sys._current_frames() then f_back) killed the live daemon with SIGSEGV in
# CPython's frame_back_get. The sampler now signals the loop thread and the
# handler walks its own stack; these pin that no other thread walks a frame.
# The pin is structural on purpose: the crash reproduces on the free-threaded
# build (python3.14t, 4/5 runs of 20s) and not on the GIL build this suite
# runs on (0/3), so a stress run here would pass against the old code.

import signal
import sys
import threading

from claude_launcher.daemon import loop_lag as loop_lag_mod


@needs_sampler
def test_every_stack_is_read_on_the_loop_thread(monkeypatch):
    readers = []
    real = loop_lag_mod.frame_stack

    def recording(frame, *a, **kw):
        readers.append(threading.get_ident())
        return real(frame, *a, **kw)

    def no_cross_thread_reads():
        raise AssertionError("the sampler read another thread's frames")

    monkeypatch.setattr(loop_lag_mod, "frame_stack", recording)
    monkeypatch.setattr(sys, "_current_frames", no_cross_thread_reads)

    async def go(lag):
        lag.start()
        try:
            await asyncio.sleep(0.1)
            _hold_the_loop_for_test(0.6)
            await asyncio.sleep(0.2)
        finally:
            await lag.stop()

    lag = LoopLag(interval=0.02, log_threshold=0.2)
    lag.sampler.sample_interval = 0.02
    asyncio.run(go(lag))
    assert readers, "no stack was sampled"
    assert set(readers) == {threading.main_thread().ident}
    assert lag.sampler.recent()[0]["samples"] == len(readers)


@needs_sampler
def test_stop_puts_back_the_signal_handler_it_found():
    def mine(signum, frame):
        pass

    before = signal.signal(loop_lag_mod.SAMPLE_SIGNAL, mine)
    try:
        async def go():
            lag = LoopLag(interval=0.02, log_threshold=0.2)
            lag.start()
            assert signal.getsignal(loop_lag_mod.SAMPLE_SIGNAL) == lag.sampler._on_signal
            await lag.stop()

        asyncio.run(go())
        assert signal.getsignal(loop_lag_mod.SAMPLE_SIGNAL) is mine
    finally:
        signal.signal(loop_lag_mod.SAMPLE_SIGNAL, before)


@needs_sampler
def test_a_loop_off_the_main_thread_runs_without_the_sampler(caplog):
    out = {}

    async def go():
        lag = LoopLag(interval=0.02, log_threshold=0.2)
        lag.start()
        out["sampler"] = lag.sampler
        await lag.stop()

    with caplog.at_level("INFO", logger="claunch.daemon.loop_lag"):
        t = threading.Thread(target=lambda: asyncio.run(go()))
        t.start()
        t.join()
    assert out["sampler"] is None
    assert "not on the main thread" in caplog.text



def test_a_platform_without_sigprof_runs_without_the_sampler(monkeypatch, caplog):
    # Windows has neither SIGPROF nor pthread_kill (claunch-5xqhd.2.1.1). The
    # loop must still run and measure lag there, only without stall stacks.
    # Patched so this runs everywhere, not only on the platform that lacks them.
    monkeypatch.setattr(loop_lag_mod, "SAMPLE_SIGNAL", None)
    out = {}

    async def go():
        lag = LoopLag(interval=0.01, log_threshold=0.2)
        assert lag.sampler is not None  # decided at start(), not construction
        lag.start()
        out["sampler"] = lag.sampler
        try:
            await asyncio.sleep(0.05)
            time.sleep(0.1)
            await asyncio.sleep(0.05)
            out["snap"] = lag.snapshot()
        finally:
            await lag.stop()

    with caplog.at_level("INFO", logger="claunch.daemon.loop_lag"):
        asyncio.run(go())
    assert out["sampler"] is None
    assert "this platform has no SIGPROF/pthread_kill" in caplog.text
    assert out["snap"]["max_ms"] >= 50.0


def test_the_census_is_empty_when_the_ready_queue_changes_under_it():
    """On the free-threaded build another thread can queue a callback while
    the census copies ``loop._ready``; the copy raises ``RuntimeError``. The
    census returns nothing instead of raising out of the stall report --
    which, during a restart's teardown, stopped the successor spawn
    (claunch-5men0)."""

    class Mutating:
        def __iter__(self):
            raise RuntimeError("deque mutated during iteration")

    class Loop:
        _ready = Mutating()

    assert LoopLag()._ready_census(Loop()) == []


def test_stop_does_not_raise_what_the_measuring_task_raised(caplog):
    import logging

    async def go():
        lag = LoopLag(interval=0.01, sample_stalls=False)

        async def broken():
            raise RuntimeError("deque mutated during iteration")

        lag._task = asyncio.ensure_future(broken())
        await asyncio.sleep(0)
        await lag.stop()   # raised RuntimeError before claunch-5men0
        return lag._task

    with caplog.at_level(logging.ERROR, logger="claunch.daemon.loop_lag"):
        assert asyncio.run(go()) is None
    assert any("loop-lag task failed" in r.getMessage() for r in caplog.records)


# -- whole-process pause values (claunch-0ephi.24, claunch-1o4bz.3) ---------- #


def test_gc_log_times_real_collections_and_sums_only_the_overlap():
    import gc

    from claude_launcher.daemon.loop_lag import GcLog

    log = GcLog()
    log.install()
    try:
        before = time.monotonic()
        gc.collect()
        after = time.monotonic()
    finally:
        log.uninstall()
    seconds, count, oldest = log.overlap(before, after)
    assert count >= 1 and oldest == 2 and seconds >= 0.0
    assert log.overlap(after + 1, after + 2) == (0.0, 0, -1)
    assert log._callback not in gc.callbacks


def test_gc_log_counts_a_collection_cut_by_the_window_edge_partially():
    from claude_launcher.daemon.loop_lag import GcLog

    clock = iter([10.0, 14.0])
    log = GcLog(clock=lambda: next(clock))
    log._callback("start", {"generation": 1})
    log._callback("stop", {"generation": 1, "collected": 5})
    seconds, count, oldest = log.overlap(12.0, 20.0)
    assert (round(seconds, 3), count, oldest) == (2.0, 1, 1)


def test_proc_stat_reads_major_faults_and_rss_on_linux():
    import sys

    from claude_launcher.daemon.loop_lag import proc_stat

    stat = proc_stat()
    if not sys.platform.startswith("linux"):
        assert stat is None
        return
    faults, rss = stat
    assert faults >= 0 and rss > 1024 * 1024


def test_a_report_carries_the_three_pause_values(caplog):
    import collections

    sampler = StallSampler(threshold=1.0, interval=0.1)
    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        entry = sampler.report(
            6.9, 2, collections.Counter({("a.py:1 x",): 2}),
            gc=(6.5, 1, 2), thread_lag=6.8, majflt=0, rss_delta=-3 * 1048576,
        )
    assert entry["gc_s"] == 6.5 and entry["gc_collections"] == 1
    assert entry["gc_oldest_gen"] == 2
    assert entry["thread_lag_s"] == 6.8
    assert entry["majflt"] == 0 and entry["rss_delta_mb"] == -3.0
    assert "pause: gc 6.500s in 1 collection(s), oldest gen 2" in caplog.text
    assert "sampler thread late 6.800s" in caplog.text
    assert "majflt +0, rss -3.0 MB" in caplog.text


def test_a_sampled_stall_reports_sampler_lag_gc_overlap_and_fault_delta():
    import collections

    from claude_launcher.daemon.loop_lag import GcEvent

    now = [100.0]
    sampler = StallSampler(threshold=1.0, interval=0.1, sample_interval=0.05,
                           clock=lambda: now[0], poke=lambda: None)
    stats = iter([(10, 500 * 1048576), (14, 520 * 1048576)])
    sampler._proc_stat = lambda: next(stats)
    sampler.gc_log._events.append(GcEvent(100.5, 102.5, 2, 7, 0))
    reports = []
    sampler.report = lambda *a, **kw: reports.append((a, kw))
    waits = iter([2.0, 0.05])

    class Stop:
        def is_set(self):
            return False

        def wait(self, t):
            now[0] += next(waits)
            if now[0] >= 102.0:
                sampler._beat = now[0]  # the loop woke

    sampler._stop = Stop()
    beat = sampler._beat = 99.0
    sampler._sample_stall(beat)
    (args, kw), = reports
    assert round(args[0], 3) == round(102.0 - 99.0 - 0.1, 3)
    assert round(kw["thread_lag"], 3) == 1.95
    assert kw["gc"][1] == 1 and round(kw["gc"][0], 3) == 1.5
    assert kw["majflt"] == 4 and kw["rss_delta"] == 20 * 1048576


def test_a_pause_that_starts_between_samples_reports_the_sampler_late():
    # claunch-1o4bz.3 review: a whole-process pause that begins while the loop
    # is healthy freezes the sampler in _run's own wait. That wait's overshoot
    # and the /proc reading taken before it belong to the stall; read after
    # the stall is noticed they say "sampler on time, no faults".
    now = [100.0]
    sampler = StallSampler(threshold=1.0, interval=0.1, sample_interval=0.05,
                           clock=lambda: now[0], poke=lambda: None)
    stats = iter([(10, 500 * 1048576), (13, 510 * 1048576), (13, 510 * 1048576)])
    sampler._proc_stat = lambda: next(stats)
    reports = []
    sampler.report = lambda *a, **kw: reports.append((a, kw))
    # One outer wait comes back 6.9 s late (the pause); the loop beats on the
    # sampler's next tick, so _sample_stall's own wait is on time.
    waits = iter([0.05 + 6.9, 0.05])

    class Stop:
        def __init__(self):
            self.done = False

        def is_set(self):
            return self.done

        def wait(self, t):
            try:
                now[0] += next(waits)
            except StopIteration:
                self.done = True
                return True
            if now[0] > 106.96:
                sampler._beat = now[0]  # the loop woke right after
            return False

    sampler._stop = Stop()
    sampler._beat = 100.0
    sampler._run()
    (args, kw), = reports
    stalled = args[0]
    assert stalled > 6.5
    assert kw["thread_lag"] >= stalled - 0.1
    assert kw["majflt"] == 3 and kw["rss_delta"] == 10 * 1048576


# -- per-collection values and lifetime totals (claunch-lrt95.20) ----------- #


def test_gc_log_records_counts_freed_gap_and_threshold_of_each_collection():
    from claude_launcher.daemon.loop_lag import GcLog

    clock = iter([10.0, 17.75, 40.0, 40.5])
    log = GcLog(clock=lambda: next(clock))
    counts = iter([(503296, 4, 0), (1, 5, 0), (900, 0, 0), (2, 0, 0)])
    log._get_count = lambda: next(counts)
    log._get_threshold = lambda: (2000, 10, 10)
    log._callback("start", {"generation": 0})
    log._callback("stop", {"generation": 0, "collected": 12, "uncollectable": 3})
    log._callback("start", {"generation": 1})
    log._callback("stop", {"generation": 1, "collected": 4, "uncollectable": 0})
    first, second = log._events
    assert first.before == (503296, 4, 0) and first.after == (1, 5, 0)
    assert (first.collected, first.uncollectable) == (12, 3)
    assert first.gap is None and first.threshold == (2000, 10, 10)
    assert round(second.gap, 3) == round(40.0 - 17.75, 3)
    assert first.describe() == (
        "gen 0 7.750s, count 503296,4,0 -> 1,5,0, collected 12, "
        "uncollectable 3, ? since previous, threshold 2000,10,10"
    )
    assert "22.2s since previous" in second.describe()

    totals = log.totals()
    assert totals["collections"] == 2
    assert totals["seconds"] == 8.25
    assert totals["by_generation"] == [1, 1, 0]
    assert (totals["collected"], totals["uncollectable"]) == (16, 3)
    assert totals["long"] == 1 and totals["long_threshold_s"] == 1.0
    assert totals["max"]["s"] == 7.75 and totals["max"]["count_before"] == [503296, 4, 0]
    assert totals["last_long"]["collected"] == 12
    assert len(totals["threshold"]) == 3


def test_long_ones_keeps_only_collections_of_a_second_or_more_whole():
    from claude_launcher.daemon.loop_lag import GcEvent, GcLog

    log = GcLog()
    log._events.extend([
        GcEvent(10.0, 10.4, 0, 1, 0),
        GcEvent(11.0, 18.0, 0, 2, 0),
        GcEvent(30.0, 32.0, 2, 3, 0),
    ])
    long = log.long_ones(12.0, 20.0)
    assert [(e.t0, e.t1) for e in long] == [(11.0, 18.0)]  # not cut to the window
    assert log.overlap(12.0, 20.0)[1] == 1


def test_the_pause_line_itemises_each_long_collection_after_the_old_prefix(caplog):
    import collections

    from claude_launcher.daemon.loop_lag import GcEvent

    sampler = StallSampler(threshold=1.0, interval=0.1)
    ev = GcEvent(100.0, 107.743, 0, 12, 0, (503296, 4, 0), (1, 5, 0), 41.5,
                 (2000, 10, 10))
    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        entry = sampler.report(
            7.775, 1, collections.Counter({("a.py:1 x",): 1}),
            gc=(7.743, 1, 0), thread_lag=7.7, gc_long=[ev],
        )
    assert (
        "  pause: gc 7.743s in 1 collection(s), oldest gen 0 "
        "[gen 0 7.743s, count 503296,4,0 -> 1,5,0, collected 12, "
        "uncollectable 0, 41.5s since previous, threshold 2000,10,10]; "
        "sampler thread late 7.700s"
    ) in caplog.text
    assert entry["gc_long"] == [{
        "s": 7.743, "generation": 0, "collected": 12, "uncollectable": 0,
        "count_before": [503296, 4, 0], "count_after": [1, 5, 0],
        "since_previous_s": 41.5, "threshold": [2000, 10, 10],
    }]


def test_a_stall_without_long_collections_keeps_the_old_line(caplog):
    import collections

    sampler = StallSampler(threshold=1.0, interval=0.1)
    with caplog.at_level("WARNING", logger="claunch.daemon.loop_lag"):
        entry = sampler.report(2.0, 1, collections.Counter(), gc=(0.3, 2, 0),
                               gc_long=[])
    assert "pause: gc 0.300s in 2 collection(s), oldest gen 0\n" in caplog.text + "\n"
    assert "[" not in caplog.text.split("pause: ", 1)[1].splitlines()[0]
    assert "gc_long" not in entry


def test_a_sampled_stall_passes_its_long_collections_to_the_report():
    from claude_launcher.daemon.loop_lag import GcEvent

    now = [100.0]
    sampler = StallSampler(threshold=1.0, interval=0.1, sample_interval=0.05,
                           clock=lambda: now[0], poke=lambda: None)
    sampler._proc_stat = lambda: None
    long_ev = GcEvent(100.2, 101.9, 0, 9, 0)
    sampler.gc_log._events.extend([GcEvent(100.1, 100.15, 0, 1, 0), long_ev])
    reports = []
    sampler.report = lambda *a, **kw: reports.append(kw)
    waits = iter([2.0, 0.05])

    class Stop:
        def is_set(self):
            return False

        def wait(self, t):
            now[0] += next(waits)
            if now[0] >= 102.0:
                sampler._beat = now[0]

    sampler._stop = Stop()
    sampler._sample_stall(sampler._beat)
    (kw,) = reports
    assert kw["gc_long"] == [long_ev]
    assert kw["gc"][1] == 2


def test_gc_totals_are_the_samplers_and_none_without_one():
    from claude_launcher.daemon.loop_lag import LoopLag

    assert LoopLag(sample_stalls=False).gc_totals() is None
    lag = LoopLag()
    totals = lag.gc_totals()
    assert totals["collections"] == 0 and totals["max"] is None
    assert len(totals["count_now"]) == 3
