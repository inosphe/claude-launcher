"""Per-category loop occupancy sampler (claunch-c2k7k)."""

from __future__ import annotations

import signal
import threading
import time

import pytest

from claude_launcher.daemon import loop_lag as loop_lag_mod
from claude_launcher.daemon import loop_occupancy as occ


#: Both samplers need their signal and signal.pthread_kill. Windows has
#: neither, and the collector also needs the loop on the main thread.
_WHY_NO_COLLECTOR = occ.can_collect()
needs_collector = pytest.mark.skipif(
    _WHY_NO_COLLECTOR is not None,
    reason=f"loop occupancy unavailable: {_WHY_NO_COLLECTOR}",
)
needs_stall_sampler = pytest.mark.skipif(
    loop_lag_mod.can_sample() is not None,
    reason=f"stall sampler unavailable: {loop_lag_mod.can_sample()}",
)


# -- classification ------------------------------------------------------
def test_the_innermost_project_frame_is_the_category():
    assert occ.category_from_frames([
        "claude_launcher/daemon/rag.py:2568 search",
        "claude_launcher/daemon/api.py:24481 h_search",
    ]) == "daemon/rag.py:search"


def test_the_loop_entry_is_not_a_category():
    # main -> run_forever -> _run_once is the loop itself, not work in main.
    assert occ.category_from_frames([
        "base_events.py:2019 _run_once",
        "base_events.py:678 run_forever",
        "claude_launcher/daemon/__main__.py:1700 main",
    ]) == "scheduling-only"


def test_the_sampler_reading_its_own_frames_is_not_a_category():
    category = occ.category_from_frames([
        "claude_launcher/daemon/loop_lag.py:103 frame_stack",
        "base_events.py:2019 _run_once",
        "claude_launcher/daemon/__main__.py:1700 main",
    ])
    assert category == "scheduling-only"


def test_a_selector_wait_is_its_own_row():
    assert occ.category_from_frames([
        "selectors.py:452 select",
        "base_events.py:2019 _run_once",
    ]) == "selector-wait"


def test_a_dependency_frame_keeps_its_package():
    assert occ.category_from_frames([
        "aiohttp/web_protocol.py:764 finish_response",
        "base_events.py:2019 _run_once",
    ]).startswith("library:aiohttp")


def test_the_file_path_is_shortened_for_both_installs():
    # Installed, editable and a relative checkout path all name the package.
    assert occ._where("src/claude_launcher/daemon/rag.py") == "claude_launcher/daemon/rag.py"
    assert occ._where("/x/site-packages/aiohttp/web_protocol.py") == "aiohttp/web_protocol.py"
    assert occ._where("<frozen importlib._bootstrap>") == "<frozen importlib._bootstrap>"


def test_tagged_strings_are_categorised():
    # A dependency keeps its package; a bare stdlib frame is loop machinery.
    assert occ.category_from_frames(["yaml/__init__.py:1 load"]) == "library:yaml"
    assert occ.category_from_frames(["__init__.py:1 dumps"]) == "scheduling-only"


# -- report --------------------------------------------------------------
class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_report_converts_samples_to_wall_seconds(caplog):
    clock = _Clock()
    cpu = {"v": 10.0}
    sample = LoopOccupancyStub(clock=clock, cpu=lambda: cpu["v"], interval=1.0)
    # Ten one-second samples over a ten-second window: seven of one category,
    # three of another. The rows are wall seconds; loop_cpu is separate.
    for _ in range(7):
        sample.observe_frames(["claude_launcher/daemon/mesh.py:100 _worker",
                               "base_events.py:2019 _run_once"])
    for _ in range(3):
        sample.observe_frames(["claude_launcher/daemon/rag.py:2488 search_stream"])
    clock.t = 10.0
    cpu["v"] = 12.0  # two CPU seconds over a ten-second window
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        entry = sample.report()
    assert entry["window_s"] == 10.0
    assert entry["loop_cpu_s"] == 2.0
    assert entry["samples"] == 10
    assert entry["covered_s"] == 10.0
    assert entry["coverage"] == 1.0
    assert entry["unmeasured_s"] == 0.0
    by_cat = {r["category"]: r for r in entry["categories"]}
    assert by_cat["daemon/mesh.py:_worker"]["seconds"] == 7.0
    assert by_cat["daemon/rag.py:search_stream"]["seconds"] == 3.0
    assert "loop occupancy: window=10.0s samples=10 pokes=0" in caplog.text
    assert "covered=10.0s lost=0" in caplog.text
    assert "loop_cpu=2.00s" in caplog.text


def test_a_slow_poke_is_drift_not_a_lost_signal(caplog):
    # The poke cadence is `_stop.wait(interval)` plus wake-up cost, so the
    # real period is longer than `interval`. The rows scale by the measured
    # period; with no lost signal, samples and pokes match.
    clock = _Clock()
    sample = LoopOccupancyStub(clock=clock, cpu=lambda: 0.0, interval=0.5)
    for _ in range(10):
        sample.observe_frames(["claude_launcher/daemon/mesh.py:100 _worker"])
    for t in range(1, 11):
        clock.t = float(t)
        sample.note_poke()
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        entry = sample.report()
    assert entry["window_s"] == 10.0
    assert entry["pokes"] == 10
    assert entry["lost_samples"] == 0
    assert entry["poke_period_s"] == 1.0
    assert entry["mean_period_s"] == 1.0
    assert entry["covered_s"] == 10.0
    assert entry["unmeasured_s"] == 0.0
    assert entry["categories"][0]["seconds"] == 10.0
    assert "mean_period=1000.0ms" in caplog.text


def test_a_poke_without_a_sample_is_reported_as_lost():
    clock = _Clock()
    sample = LoopOccupancyStub(clock=clock, cpu=lambda: 0.0, interval=1.0)
    for _ in range(10):
        sample.observe_frames(["claude_launcher/daemon/mesh.py:100 _worker"])
    # Twelve pokes, ten samples: two signals never landed. The window is the
    # poke span; the two missing intervals are `unmeasured`.
    for t in range(1, 13):
        clock.t = float(t)
        sample.note_poke()
    entry = sample.report()
    assert entry["window_s"] == 12.0
    assert entry["pokes"] == 12
    assert entry["samples"] == 10
    assert entry["lost_samples"] == 2
    assert entry["poke_period_s"] == 1.0
    assert entry["mean_period_s"] == 1.2
    assert entry["covered_s"] == 10.0
    assert entry["unmeasured_s"] == 2.0


def test_report_reports_the_elapsed_time_it_did_not_cover(caplog):
    # A long C call defers the signals; the window it left uncovered is its
    # own row, and the categories are not scaled to fill it.
    clock = _Clock()
    sample = LoopOccupancyStub(clock=clock, cpu=lambda: 1.0, interval=1.0)
    for _ in range(10):
        sample.observe_frames(["claude_launcher/daemon/mesh.py:100 _worker"])
    clock.t = 20.0
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        entry = sample.report()
    assert entry["window_s"] == 20.0
    assert entry["covered_s"] == 10.0
    assert entry["coverage"] == 0.5
    assert entry["unmeasured_s"] == 10.0
    assert entry["categories"][0]["seconds"] == 10.0
    assert "unmeasured" in caplog.text


def test_report_without_samples_returns_none():
    clock = _Clock()
    sample = LoopOccupancyStub(clock=clock, cpu=lambda: 0.0)
    clock.t = 10.0
    assert sample.report() is None


class LoopOccupancyStub(occ.LoopOccupancy):
    """A LoopOccupancy whose frames are given rather than sampled."""

    def __init__(self, *, clock, cpu, interval=occ.INTERVAL):
        super().__init__(clock=clock, poke=lambda: None, cpu_reader=cpu,
                         interval=interval)
        self._collecting = True

    def observe_frames(self, frames):
        self._pending.append(occ.category_from_frames(frames))


# -- signal coexistence (the parent's constraint) ------------------------
@needs_collector
@needs_stall_sampler
def test_occupancy_does_not_touch_the_stall_sampler_signal():
    sentinel = lambda signum, frame: None  # noqa: E731
    saved_prof = signal.signal(loop_lag_mod.SAMPLE_SIGNAL, sentinel)
    saved_vtalrm = signal.signal(occ.SAMPLE_SIGNAL, sentinel)
    try:
        sampler = loop_lag_mod.StallSampler(threshold=99.0, interval=0.1)
        sampler._installed = True
        sampler._previous_handler = sentinel
        signal.signal(loop_lag_mod.SAMPLE_SIGNAL, sampler._on_signal)

        with_subprocess = occ.LoopOccupancy(interval=99.0, report_interval=99.0)
        with_subprocess.start()
        try:
            assert signal.getsignal(occ.SAMPLE_SIGNAL) == with_subprocess._on_signal
            # The stall sampler's SIGPROF handler is untouched.
            assert signal.getsignal(loop_lag_mod.SAMPLE_SIGNAL) == sampler._on_signal
        finally:
            with_subprocess.stop()
        # Stopping occupancy must put back only its own signal.
        assert signal.getsignal(occ.SAMPLE_SIGNAL) is sentinel
        assert signal.getsignal(loop_lag_mod.SAMPLE_SIGNAL) == sampler._on_signal
    finally:
        signal.signal(loop_lag_mod.SAMPLE_SIGNAL, saved_prof)
        signal.signal(occ.SAMPLE_SIGNAL, saved_vtalrm)


@needs_collector
@needs_stall_sampler
def test_both_samplers_collect_and_survive_a_stop():
    sampler = loop_lag_mod.StallSampler(threshold=99.0, interval=0.1)
    sampler.start(threading.get_ident())
    collector = occ.LoopOccupancy(interval=99.0, report_interval=99.0)
    collector.start()
    try:
        sampler._collecting = True
        signal.pthread_kill(threading.get_ident(), loop_lag_mod.SAMPLE_SIGNAL)
        _wait_until(lambda: len(sampler._pending) > 0)
        signal.pthread_kill(threading.get_ident(), occ.SAMPLE_SIGNAL)
        _wait_until(lambda: len(collector._pending) > 0)
        assert len(sampler._pending) > 0 and len(collector._pending) > 0

        # Stop one; the other keeps collecting.
        collector.stop()
        before = len(sampler._pending)
        sampler._collecting = True
        signal.pthread_kill(threading.get_ident(), loop_lag_mod.SAMPLE_SIGNAL)
        _wait_until(lambda: len(sampler._pending) > before)
        assert len(sampler._pending) > before
    finally:
        collector.stop()
        sampler.stop()


def _wait_until(predicate, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return False


@needs_collector
def test_start_installs_and_stop_restores_the_vtalrm_handler():
    def mine(signum, frame):
        pass

    before = signal.signal(occ.SAMPLE_SIGNAL, mine)
    try:
        collector = occ.LoopOccupancy(interval=99.0, report_interval=99.0)
        collector.start()
        assert signal.getsignal(occ.SAMPLE_SIGNAL) == collector._on_signal
        collector.stop()
        assert signal.getsignal(occ.SAMPLE_SIGNAL) is mine
    finally:
        signal.signal(occ.SAMPLE_SIGNAL, before)


@needs_collector
def test_a_second_sampler_leaves_the_first_owner_alone(caplog):
    # A process has one handler per signal; a second live sampler would
    # replace the first's and its stop would restore the wrong one.
    first = occ.LoopOccupancy(interval=99.0, report_interval=99.0)
    first.start()
    try:
        second = occ.LoopOccupancy(interval=99.0, report_interval=99.0)
        with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
            second.start()
        assert signal.getsignal(occ.SAMPLE_SIGNAL) == first._on_signal
        assert "another sampler already owns the signal" in caplog.text
        assert second._thread is None
        second.stop()
        assert signal.getsignal(occ.SAMPLE_SIGNAL) == first._on_signal
    finally:
        first.stop()


def test_disabled_by_env(monkeypatch, caplog):
    monkeypatch.setenv(occ.ENV, "0")
    assert occ.enabled_from_env() is False
    monkeypatch.delenv(occ.ENV, raising=False)
    assert occ.enabled_from_env() is True
    # An explicitly disabled sampler installs nothing.
    collector = occ.LoopOccupancy(enabled=False)
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        collector.start()
        collector.stop()
    assert "loop occupancy off" in caplog.text


# -- loop CPU from /proc (claunch-c2k7k.3) --------------------------------
def test_the_proc_stat_line_is_parsed_past_a_paren_in_the_command():
    # Field 2 is the command in parens and may itself hold spaces and ')';
    # the counters are counted from the last ')'. utime=100, stime=50 ticks.
    raw = "1234 (python (3.14) worker) S " + " ".join(["0"] * 10) + " 100 50 3 0 rest\n"
    assert occ.parse_loop_cpu(raw, ticks=100) == 1.5


def test_a_truncated_stat_line_is_none_rather_than_a_guess():
    assert occ.parse_loop_cpu("1234 (python) S 0 0") is None


def test_read_loop_cpu_reads_this_process_when_proc_exists():
    cpu = occ.read_loop_cpu()
    if not occ.os.path.exists("/proc/self/stat"):
        assert cpu is None
    else:
        assert isinstance(cpu, float) and cpu >= 0.0


# -- stop reports the last window, idempotently ---------------------------
def _partial(clock, samples=6, cpu=0.0):
    sample = LoopOccupancyStub(clock=clock, cpu=lambda: cpu, interval=1.0)
    for _ in range(samples):
        sample.observe_frames(["claude_launcher/daemon/mesh.py:100 _worker"])
    return sample


def test_stop_reports_the_samples_since_the_last_report(caplog):
    # The background thread reports every report_interval; what it gathered
    # after its last one used to be dropped at shutdown.
    clock = _Clock()
    sample = _partial(clock)
    sample._running = True
    clock.t = 6.0
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        entry = sample.stop()
    assert entry["window_s"] == 6.0 and entry["samples"] == 6
    assert entry["categories"][0]["seconds"] == 6.0
    assert "loop occupancy: window=6.0s" in caplog.text
    assert sample.recent() is entry


def test_stop_without_start_reports_nothing(caplog):
    clock = _Clock()
    sample = _partial(clock)                    # samples, but never started
    clock.t = 6.0
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        assert sample.stop() is None
    assert "loop occupancy" not in caplog.text
    assert sample.recent() is None


def test_a_second_stop_does_not_report_the_same_window_again(caplog):
    clock = _Clock()
    sample = _partial(clock)
    sample._running = True
    clock.t = 6.0
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        assert sample.stop() is not None
        clock.t = 100.0
        assert sample.stop() is None
    assert caplog.text.count("loop occupancy: window=") == 1


def test_stop_after_its_thread_ended_still_restores_and_reports(caplog):
    clock = _Clock()
    sample = _partial(clock)
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    sample._thread, sample._running = dead, True
    clock.t = 6.0
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        assert sample.stop() is not None
    assert sample._thread is None


def test_stop_with_no_samples_returns_none(caplog):
    # A window with no samples is not a report: the arithmetic has nothing to
    # divide and the caller must not mistake None for zero occupancy.
    clock = _Clock()
    sample = LoopOccupancyStub(clock=clock, cpu=lambda: 0.0)
    sample._running = True
    clock.t = 6.0
    with caplog.at_level("INFO", logger="claunch.daemon.loop_occupancy"):
        assert sample.stop() is None
    assert "loop occupancy: window=" not in caplog.text


# -- the app's wiring ------------------------------------------------------
def test_the_app_starts_the_sampler_on_startup_and_stops_it_on_shutdown():
    import asyncio
    import inspect
    from claude_launcher.daemon import api

    class Recorder:
        def __init__(self):
            self.calls = []

        def start(self):
            self.calls.append("start")

        def stop(self):
            self.calls.append("stop")

    app = {"loop_occupancy": Recorder()}
    asyncio.run(api._start_loop_occupancy(app))
    asyncio.run(api._stop_loop_occupancy(app))
    assert app["loop_occupancy"].calls == ["start", "stop"]
    source = inspect.getsource(api.build_app)
    assert "on_startup.append(_start_loop_occupancy)" in source
    assert "on_shutdown.append(_stop_loop_occupancy)" in source
