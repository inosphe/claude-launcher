"""Worker measurements: OS idle signals through injected callables."""

import sys

import pytest

from claude_launcher import worker_measure as wm

IOREG = '''+-o IOHIDSystem  <class IOHIDSystem>
    {
      "HIDIdleTime" = 4200000000
    }'''


def test_idle_ticks_are_a_modular_difference():
    assert wm.idle_from_ticks((1000, 4000)) == 3.0
    # GetTickCount wrapped after the last input
    assert wm.idle_from_ticks(((1 << 32) - 1000, 1000)) == 2.0
    assert wm.idle_from_ticks(None) is None


def test_macos_hid_idle_time_is_nanoseconds():
    assert wm.parse_hid_idle(IOREG) == 4.2
    assert wm.parse_hid_idle("nothing here") is None
    assert wm.macos_idle_seconds(lambda: IOREG) == 4.2


def test_macos_failure_means_no_signal():
    def boom():
        raise OSError("no ioreg")
    assert wm.macos_idle_seconds(boom) is None


def test_each_platform_calls_only_its_own_source():
    calls = []
    kw = dict(windows=lambda: calls.append("w") or 7.0, macos=lambda: calls.append("m") or 9.0)
    assert wm.input_idle_seconds("win32", **kw) == 7.0
    assert wm.input_idle_seconds("darwin", **kw) == 9.0
    assert calls == ["w", "m"]


@pytest.mark.parametrize("platform", ["linux", "linux2", "freebsd14"])
def test_platforms_without_a_signal_report_none(platform):
    def never():
        raise AssertionError("must not be called")
    assert wm.input_idle_seconds(platform, windows=never, macos=never) is None


def test_a_failing_os_call_reports_none():
    def boom():
        raise RuntimeError("api")
    assert wm.input_idle_seconds("win32", windows=boom) is None


def test_measure_turns_two_counter_readings_into_a_policy_reading():
    first = {"t": 0.0, "cpu_busy": 0, "cpu_total": 100, "mem_total": 8 * 2**30,
             "mem_available": 4 * 2**30, "cpus": 8, "source": "test"}
    second = {**first, "t": 1.0, "cpu_busy": 25, "cpu_total": 200}
    seq = iter([first, second])
    r = wm.measure(counters=lambda: next(seq), sleep=lambda s: None, idle=lambda: 12.0)
    assert r.cpu_pct == 25.0
    assert r.mem_available_mb == 4096.0
    assert (r.idle_seconds, r.cpus) == (12.0, 8)


def test_real_counters_give_a_sane_reading():
    r = wm.measure(interval=0.05)
    assert 0 <= r.cpu_pct <= 100 and r.mem_available_mb > 0 and r.cpus >= 1


def test_this_host_input_idle_is_none_off_windows_and_macos():
    if sys.platform in ("win32", "darwin"):
        pytest.skip("platform has an input signal")
    assert wm.input_idle_seconds() is None
