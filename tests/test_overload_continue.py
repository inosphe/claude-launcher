"""The overload continue clock (daemon/overload_continue.py, claunch-qot08)."""

from types import SimpleNamespace

import pytest

from claude_launcher import store
from claude_launcher.daemon import overload_continue as oc
from claude_launcher.daemon.session import STATUS_BUSY, STATUS_IDLE

CFG = {
    "overload_continue": True,
    "overload_continue_initial": 30.0,
    "overload_continue_factor": 2.0,
    "overload_continue_cap": 200.0,
    "overload_continue_max": 0,
}


class FakeSession:
    def __init__(self, name, fault=None, status=STATUS_IDLE):
        self.sdef = SimpleNamespace(name=name)
        self.exited = False
        self.kill_requested = False
        self.held_at = None
        self._fault = fault
        self._status = status
        self.typed = []

    def fault(self):
        return self._fault

    def status(self, threshold=None):
        return self._status

    def queue_delivery(self, text, **_):
        self.typed.append(text)
        return True


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = list(sessions)

    def list(self):
        return list(self.sessions)


def _overloaded(**over):
    return {"kind": "overloaded", "active": True, "code": "529", **over}


def _run(manager, states, *times):
    return [oc.sweep(manager, states, CFG, now=t) for t in times]


@pytest.mark.parametrize(
    "n, text",
    [(1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"), (11, "11th"), (12, "12th"),
     (13, "13th"), (21, "21st"), (22, "22nd"), (101, "101st"), (111, "111th")],
)
def test_ordinal(n, text):
    assert oc.ordinal(n) == text


def test_the_message_names_the_count_and_the_reason():
    assert oc.message(3, {"code": "529"}) == (
        "3rd continue (API Error 529: provider overloaded, retrying)")


def test_backoff_doubles_from_the_initial_delay_and_stops_at_the_cap():
    assert [oc.delay_before(n, CFG) for n in (1, 2, 3, 4, 5, 6)] == [
        30.0, 60.0, 120.0, 200.0, 200.0, 200.0]


def test_the_first_sighting_waits_the_initial_delay_then_sends_the_1st_continue():
    s = FakeSession("a", _overloaded())
    states = {}
    out = _run(FakeManager(s), states, 1000, 1029, 1030)
    assert out == [[], [], ["a"]]
    assert s.typed == ["1st continue (API Error 529: provider overloaded, retrying)"]


def test_each_message_waits_longer_than_the_one_before():
    s = FakeSession("a", _overloaded())
    states = {}
    # first seen at 0; 1st at 30; 2nd due 60 s later (90); 3rd due 120 s later (210)
    # the real clock passes every 15 s, and each pass that still reads the 529
    # refreshes "seen", so the count survives a wait longer than the reset window
    out = _run(FakeManager(s), states, *range(0, 211, 15))
    assert [t for t, sent in zip(range(0, 211, 15), out) if sent] == [30, 90, 210]
    assert [t.split(" ")[0] for t in s.typed] == ["1st", "2nd", "3rd"]


def test_max_messages_per_run_stops_the_clock_for_that_session():
    cfg = {**CFG, "overload_continue_max": 2, "overload_continue_cap": 30.0}
    s = FakeSession("a", _overloaded())
    states = {}
    for t in (0, 30, 60, 90, 120):
        oc.sweep(FakeManager(s), states, cfg, now=t)
    assert len(s.typed) == 2


def test_busy_held_exited_and_other_kinds_are_left_alone():
    sessions = [
        FakeSession("busy", _overloaded(), status=STATUS_BUSY),
        FakeSession("net", {"kind": "network", "active": True}),
        FakeSession("old", _overloaded(cleared="2026-12-08T00:00:00+00:00")),
        FakeSession("none", None),
    ]
    held = FakeSession("held", _overloaded())
    held.held_at = "2026-12-08T00:00:00+00:00"
    gone = FakeSession("gone", _overloaded())
    gone.exited = True
    manager = FakeManager(*sessions, held, gone)
    states = {}
    _run(manager, states, 0, 30, 1000)
    assert all(not s.typed for s in manager.sessions)


def test_a_reading_past_its_window_still_counts_until_it_is_cleared():
    s = FakeSession("a", _overloaded(active=False, held=False))
    states = {}
    assert _run(FakeManager(s), states, 0, 30) == [[], ["a"]]


def test_the_count_starts_over_after_a_quiet_stretch():
    s = FakeSession("a", _overloaded())
    states = {}
    _run(FakeManager(s), states, 0, 30)
    assert states["a"]["count"] == 1
    s._fault = None
    oc.sweep(FakeManager(s), states, CFG, now=30 + oc.RESET_QUIET + 1)
    assert "a" not in states
    s._fault = _overloaded()
    t = 30 + oc.RESET_QUIET + 2
    out = _run(FakeManager(s), states, t, t + 30)
    assert out == [[], ["a"]]
    assert s.typed[-1].startswith("1st continue")


def test_a_short_recovery_keeps_counting():
    s = FakeSession("a", _overloaded())
    states = {}
    _run(FakeManager(s), states, 0, 30)
    s._fault = None
    oc.sweep(FakeManager(s), states, CFG, now=60)
    s._fault = _overloaded()
    _run(FakeManager(s), states, 90)
    assert [t.split(" ")[0] for t in s.typed] == ["1st", "2nd"]


def test_the_count_survives_a_daemon_restart():
    s = FakeSession("a", _overloaded())
    states = {}
    _run(FakeManager(s), states, 0, 30)
    assert oc.read_record("a")["count"] == 1
    # a restarted daemon has an empty map; the record keeps the count and
    # the next due time, so it neither starts over nor sends at once
    fresh = {}
    assert oc.sweep(FakeManager(s), fresh, CFG, now=31) == []
    assert oc.sweep(FakeManager(s), fresh, CFG, now=90) == ["a"]
    assert s.typed[-1].startswith("2nd continue")


def test_a_refused_delivery_is_not_counted():
    s = FakeSession("a", _overloaded())
    s.queue_delivery = lambda text, **_: False
    states = {}
    assert _run(FakeManager(s), states, 0, 30, 31) == [[], [], []]
    assert states["a"]["count"] == 0


def test_the_switch_and_the_numbers_are_daemon_settings():
    for key, value in oc.DEFAULTS.items():
        assert store.DAEMON_DEFAULTS[key] == value
    assert oc.enabled({"overload_continue": False}) is False
    assert oc.enabled({}) is True


def test_the_clock_does_nothing_while_the_switch_is_off():
    s = FakeSession("a", _overloaded())
    clock = oc.OverloadContinueClock(
        FakeManager(s), config=lambda: {**CFG, "overload_continue": False})
    assert clock.pass_once() == [] and clock.pass_once() == []
    assert s.typed == []


def test_bad_config_values_fall_back_to_usable_ones():
    cfg = {"overload_continue_initial": "x", "overload_continue_factor": 0,
           "overload_continue_cap": float("nan")}
    assert oc.delay_before(1, cfg) == 30.0
    assert oc.delay_before(3, cfg) == 30.0


def test_default_backoff_reaches_the_4th_message_through_the_real_detector():
    """The kind's 300 s window ends before the 4th message (t0+450 s) is due and a
    stopped harness repaints nothing, so only the not-cleared rule keeps it going."""
    import asyncio

    from claude_launcher.daemon import session_fault

    clock = {"t": 100.0}
    det = session_fault.Detector("claude", clock=lambda: clock["t"])

    class Screen:
        rows = ["  API Error: 529 Overloaded", ""]

        def tail_lines(self, count):
            return self.rows

    s = FakeSession("a")
    s.fault = lambda: det.view(clock["t"])
    asyncio.run(det.scan(Screen(), now=clock["t"]))
    cfg = {**oc.DEFAULTS}
    states = {}
    sent = []
    for t in range(100, 4100, 5):
        clock["t"] = float(t)
        if oc.sweep(FakeManager(s), states, cfg, now=float(t)):
            sent.append(t)
            # the harness got the message and stalled again; the same screen is repainted
            asyncio.run(det.scan(Screen(), now=float(t)))
    assert [m.split(" ")[0] for m in s.typed][:4] == ["1st", "2nd", "3rd", "4th"]
    assert det.view(4090.0)["active"] is False


def test_the_count_starts_over_once_the_session_has_answered(home):
    # a response clears the 529 reading; after overload_continue_reset
    # seconds without one the next 529 is a new episode (claunch-ldru5)
    s = FakeSession("a", _overloaded())
    states = {}
    _run(FakeManager(s), states, 0, 30, 90)
    assert [t.split(" ")[0] for t in s.typed] == ["1st", "2nd"]
    s._fault = None
    oc.sweep(FakeManager(s), states, CFG, now=100)
    assert "a" in states
    oc.sweep(FakeManager(s), states, CFG, now=90 + oc.RESET_QUIET + 1)
    assert "a" not in states and oc.read_record("a") is None
    s._fault = _overloaded()
    t = 200
    assert _run(FakeManager(s), states, t, t + 30) == [[], ["a"]]
    assert s.typed[-1].startswith("1st continue")


def test_the_reset_window_is_a_daemon_setting():
    assert store.DAEMON_DEFAULTS["overload_continue_reset"] == oc.RESET_QUIET
    s = FakeSession("a", _overloaded())
    states = {}
    cfg = {**CFG, "overload_continue_reset": 5.0}
    oc.sweep(FakeManager(s), states, cfg, now=0)
    oc.sweep(FakeManager(s), states, cfg, now=30)
    s._fault = None
    oc.sweep(FakeManager(s), states, cfg, now=36)
    assert "a" not in states


def test_the_timer_chip_carries_the_count_and_the_next_due_time(home):
    s = FakeSession("a", _overloaded())
    states = {}
    _run(FakeManager(s), states, 1000, 1030)
    chip = oc.timer(s, CFG, now=1031)
    assert chip["source"] == "fault" and chip["kind"] == "continue"
    assert chip["label"] == "529 retry 1 sent"
    assert chip["id"] == "overload-continue-1"
    assert chip["due"] == pytest.approx(1090.0)
    assert chip["since"] == pytest.approx(1030.0)
    assert "2nd continue" in chip["detail"]


def test_the_timer_chip_shows_the_limit_when_there_is_one(home):
    s = FakeSession("a", _overloaded())
    states = {}
    cfg = {**CFG, "overload_continue_max": 4}
    oc.sweep(FakeManager(s), states, cfg, now=0)
    oc.sweep(FakeManager(s), states, cfg, now=30)
    assert oc.timer(s, cfg)["label"] == "529 retry 1/4 sent"


def test_there_is_no_chip_without_an_overload_a_record_or_the_switch(home):
    s = FakeSession("a", _overloaded())
    assert oc.timer(s, CFG) is None  # no counter yet
    _run(FakeManager(s), {}, 0)
    assert oc.timer(s, CFG) is not None
    assert oc.timer(s, {**CFG, "overload_continue": False}) is None
    s._fault = None
    assert oc.timer(s, CFG) is None
    s._fault = _overloaded(cleared="2026-12-09T00:00:00+00:00")
    assert oc.timer(s, CFG) is None


def test_the_timer_line_asks_this_clock_through_the_fault_source(home):
    from claude_launcher.daemon import session_timers

    s = FakeSession("a", _overloaded())
    _run(FakeManager(s), {}, 0, 30)
    manager = SimpleNamespace(get=lambda name: s)
    out = session_timers.collect("a", "", now=31.0, app={"manager": manager})
    assert [(t["source"], t["kind"]) for t in out["timers"]] == [("fault", "continue")]
