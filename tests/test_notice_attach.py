"""Daemon notices held for the next delivery (claunch-2ybw3.7, B4/B6/B8) and
the cflow2 re-nudge backoff (B2).

The default is the first thing held on to: with no ``notice_delivery``
configured every notice is typed in at once, as before. Then ``attach``:
a held notice rides on the session's next delivery in one paste, waits at
most its ``max_delay`` and then goes in alone, and an event of the entry's
``immediate_on`` sends it at once.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from claude_launcher import cflow_watch as watch_core
from claude_launcher.daemon import cflow2_clock
from claude_launcher.daemon import delivery_strategy as ds
from claude_launcher.daemon import notice_attach
from claude_launcher.daemon import resume
from claude_launcher.daemon import session as session_mod

RESUME = resume.idle_block("s1")
WATCH = watch_core.compose_block("s1", ["c1 [t] reported ok"])
WATCH_GATE = watch_core.compose_block("s1", ["c1 gate: approve plan"])
OTHER = "---\n# claunch cflow2: the run moved -- machine-generated\n---"


@pytest.fixture(autouse=True)
def _fresh_state():
    ds.reset_cache()
    ds.ESTIMATOR.reset()
    yield
    ds.reset_cache()
    ds.ESTIMATOR.reset()


def _config(monkeypatch, kinds, **extra):
    block = ds.normalize_notice_delivery({"kinds": kinds, **extra})
    monkeypatch.setattr(ds, "notice_config", lambda now=None: block)
    return block


def _session(loop):
    """A Session whose PTY write is a list (no process)."""
    s = session_mod.Session.__new__(session_mod.Session)
    s.sdef = SimpleNamespace(name="s1")
    s.exited = False
    s.held_at = None
    s._loop = loop
    s._delivery_lock = asyncio.Lock()
    s._deferred_delivery_lock = asyncio.Lock()
    s._deferred_deliveries = set()
    s._pending_deliveries = []
    s._delivery_seq = 0
    s.typed = []

    async def _deliver(text, *, force=False, wait_for_draft=False, before=None):
        s.typed.append(text() if callable(text) else text)
        return True

    s._deliver = _deliver
    return s


# --------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------- #
def test_the_default_types_every_kind_in_at_once():
    block = ds.default_notice_delivery()
    for kind in ("session_resume", "cflow_watch", "cflow2_restart", "cflow2_renudge"):
        res = ds.resolve_notice(kind, block, events=["event"])
        assert (res.strategy, res.applied, res.fallback) == ("immediate", "immediate", False)


def test_attach_is_applied_to_its_kinds_and_a_fallback_elsewhere():
    warnings: list = []
    block = ds.normalize_notice_delivery({"kinds": {
        "cflow_watch": {"mode": "attach"},
        "session_reminder": {"mode": "attach"}}}, warnings)
    assert warnings and all("session_reminder" in w for w in warnings)
    res = ds.resolve_notice("cflow_watch", block, events=["event"])
    assert (res.strategy, res.applied, res.fallback) == ("attach", "attach", False)
    assert res.attach_max_delay == ds.DEFAULT_ATTACH_MAX_DELAY == 3000.0
    res = ds.resolve_notice("session_reminder", block)
    assert (res.applied, res.fallback) == ("immediate", True)


def test_immediate_on_defaults_and_overrides():
    block = ds.normalize_notice_delivery({"kinds": {
        "cflow_watch": {"mode": "attach"},
        "session_resume": {"mode": "attach", "max_delay": 900},
        "cflow2_restart": {"mode": "attach", "immediate_on": []}}})
    gate = ds.resolve_notice("cflow_watch", block, events=["event", "gate"])
    assert (gate.applied, gate.released_by) == ("immediate", "gate")
    assert ds.resolve_notice("cflow_watch", block, events=["gate_closed"]).applied == "attach"
    for event, applied in (("busy", "immediate"), ("blank", "immediate"),
                           ("operator", "immediate"), ("background", "immediate"),
                           ("idle", "attach")):
        res = ds.resolve_notice("session_resume", block, events=[event])
        assert res.applied == applied, event
    assert ds.resolve_notice("session_resume", block, events=["idle"]).attach_max_delay == 900
    # An empty immediate_on holds every restart announcement.
    assert ds.resolve_notice("cflow2_restart", block, events=["refused"]).applied == "attach"


def test_the_restart_block_names_its_event_for_the_resolver():
    for kind, event in (("run", "run"), ("refused", "refused"),
                        ("interrupted", "interrupted"), ("missing", "missing")):
        text = cflow2_clock.restart_block({"kind": kind, "workflow": "w", "label": "t"})
        assert ds.notice_kind(text) == "cflow2_restart"
        assert ds.text_events("cflow2_restart", text) == [event]


def test_watch_lines_are_classified():
    assert watch_core.line_events(["c [t] reported"]) == ["event"]
    assert watch_core.line_events(["c gate: approve x"]) == ["gate"]
    assert watch_core.line_events(["c gate closed: x -- approved"]) == ["gate_closed"]
    for line in ("c run ended: run r status done", "c run is gone: no run",
                 "c session exited: stopped", "c is gone: the session no longer exists"):
        assert watch_core.line_events([line]) == ["ended"], line


# --------------------------------------------------------------------- #
# the session buffer
# --------------------------------------------------------------------- #
def test_a_held_notice_rides_on_the_next_delivery(home, monkeypatch):
    _config(monkeypatch, {"session_resume": {"mode": "attach"}})

    async def run():
        s = _session(asyncio.get_running_loop())
        with ds.delivery_context(notice_events=["idle"]):
            assert await s.deliver(RESUME) is True
        assert s.typed == [] and len(s.attached_notices()) == 1
        assert await s.deliver(OTHER) is True
        assert s.typed == [RESUME + "\n" + OTHER]
        assert s.attached_notices() == []
        s._attach_timer_cancel()

    asyncio.run(run())
    rows = ds.read_log(0.0)
    carrier = [r for r in rows if r.get("type") == "delivery"]
    attached = [r for r in rows if r.get("type") == "attached"]
    assert len(carrier) == 1 and carrier[0]["attached"] == 1
    assert attached[0]["kind"] == "session_resume"
    assert attached[0]["carrier"] == carrier[0]["id"] and attached[0]["cap_hit"] is False
    over = ds.overview(0.0, rows=rows)
    assert over["attached"]["notices"] == 1 and over["attached"]["carried"] == 1
    assert over["deliveries"] == 1


def test_an_immediate_event_is_typed_in_at_once(home, monkeypatch):
    _config(monkeypatch, {"session_resume": {"mode": "attach"}})

    async def run():
        s = _session(asyncio.get_running_loop())
        with ds.delivery_context(notice_events=["busy"]):
            assert await s.deliver(RESUME) is True
        assert s.typed == [RESUME]

    asyncio.run(run())
    (row,) = [r for r in ds.read_log(0.0) if r.get("type") == "delivery"]
    assert row["strategy"] == "attach" and row["released_by"] == "busy"


def _steady_wall_clock(monkeypatch):
    """Pin ``time.time`` to the host's wall clock at this moment plus the
    monotonic time since, so it never moves backwards.

    The hold, the deadline, the delivery record and the overview's window all
    read the wall clock, and the host may step it back while a test runs
    (the sweep machine's dmesg records ``Time jumped backwards``).
    A step after the timer was armed records a delay smaller than
    ``max_delay`` (claunch-mnnvd: 0.045 >= 1.0); a step after the record
    puts the rows past the overview's ``until`` and they are not counted
    (claunch-ary2g.1.5.1: cap_hits 0 == 2)."""
    start = time.time()
    origin = time.monotonic()
    monkeypatch.setattr(time, "time", lambda: start + (time.monotonic() - origin))


def _held_notice_goes_alone(monkeypatch, after_arm=None, after_record=None):
    """Two held notices, nothing following: they go in as one block once
    ``max_delay`` passes, and the log counts them as cap hits. ``after_arm``
    and ``after_record`` run once each, after the second deadline is armed and
    after the block is recorded."""
    if after_arm is not None:
        arm = session_mod.Session._attach_timer_arm
        armed = []

        def _arm(self):
            arm(self)
            armed.append(1)
            if len(armed) == 2:
                after_arm()

        monkeypatch.setattr(session_mod.Session, "_attach_timer_arm", _arm)
    if after_record is not None:
        record = ds.record

        def _record(*args, **kwargs):
            out = record(*args, **kwargs)
            after_record()
            return out

        monkeypatch.setattr(ds, "record", _record)

    async def run():
        s = _session(asyncio.get_running_loop())
        with ds.delivery_context(notice_events=["idle"]):
            await s.deliver(RESUME)
            await s.deliver(RESUME)
        assert s.typed == []
        await asyncio.sleep(1.3)
        for _ in range(20):
            if s.typed:
                break
            await asyncio.sleep(0.05)
        assert s.typed == [RESUME + "\n" + RESUME]
        assert s.attached_notices() == []

    asyncio.run(run())
    rows = ds.read_log(0.0)
    (row,) = [r for r in rows if r.get("type") == "delivery"]
    assert row["cap_hit"] is True and row["messages"] == 2 and row["delay"] >= 1.0
    assert ds.overview(0.0, rows=rows)["attached"]["cap_hits"] == 2


def test_a_held_notice_goes_alone_after_its_max_delay(home, monkeypatch):
    _config(monkeypatch, {"session_resume": {"mode": "attach", "max_delay": 1}})
    _steady_wall_clock(monkeypatch)
    _held_notice_goes_alone(monkeypatch)


@pytest.mark.parametrize("when", ["after_arm", "after_record"])
def test_the_held_notice_check_holds_when_the_host_clock_steps_back(home, monkeypatch, when):
    """The host's wall clock stepping back by 2 s at either point that failed
    in a sweep does not fail the check: the steady clock reads the host once."""
    _config(monkeypatch, {"session_resume": {"mode": "attach", "max_delay": 1}})
    host = time.time
    lag = [0.0]
    monkeypatch.setattr(time, "time", lambda: host() - lag[0])
    _steady_wall_clock(monkeypatch)

    def step():
        lag[0] = 2.0

    _held_notice_goes_alone(monkeypatch, **{when: step})
    assert lag[0] == 2.0


def test_queue_delivery_calls_on_done_when_the_notice_is_typed(home, monkeypatch):
    _config(monkeypatch, {"cflow_watch": {"mode": "attach"}})
    done: list = []

    async def run():
        s = _session(asyncio.get_running_loop())
        with ds.delivery_context(notice_events=watch_core.line_events(["c [t] reported"])):
            assert s.queue_delivery(WATCH, on_done=done.append) is True
        assert done == [] and s.typed == []
        # The gate is not held, and it carries the held line.
        with ds.delivery_context(notice_events=["gate"]):
            assert s.queue_delivery(WATCH_GATE) is True
        for _ in range(40):
            if s.typed:
                break
            await asyncio.sleep(0.05)
        assert s.typed == [WATCH + "\n" + WATCH_GATE]
        assert done == [True]

    asyncio.run(run())


def test_a_failed_carrier_puts_the_notices_back(home, monkeypatch):
    _config(monkeypatch, {"session_resume": {"mode": "attach"}})

    async def run():
        s = _session(asyncio.get_running_loop())
        with ds.delivery_context(notice_events=["idle"]):
            await s.deliver(RESUME)

        async def refuse(text, **_kw):
            return False

        s._deliver = refuse
        assert await s.deliver(OTHER) is False
        assert len(s.attached_notices()) == 1
        s._attach_timer_cancel()

    asyncio.run(run())


def test_an_ending_session_tells_the_senders(home, monkeypatch):
    _config(monkeypatch, {"cflow_watch": {"mode": "attach"}})
    done: list = []

    async def run():
        s = _session(asyncio.get_running_loop())
        s.queue_delivery(WATCH, on_done=done.append)
        s._attach_drop()
        assert done == [False] and s.attached_notices() == []

    asyncio.run(run())


def test_compose_keeps_the_order_held():
    buf = notice_attach.AttachBuffer()
    buf.hold("a", "k", 10, now=1.0)
    buf.hold("b", "k", 5, now=2.0)
    assert buf.due_at() == 7.0
    items = buf.take()
    buf.hold("c", "k", 10, now=3.0)
    buf.restore(items)
    assert notice_attach.compose(buf.items, "d") == "a\nb\nc\nd"


# --------------------------------------------------------------------- #
# resume: which event a restored session's notice carries
# --------------------------------------------------------------------- #
def test_resume_names_adopted_idle_sessions_idle_and_relaunched_ones_background():
    mgr = SimpleNamespace(adopted=["kept"], get=lambda n: None)
    nudge = resume.ResumeNudge(mgr, ["busy1"], blank=["empty"],
                               recent=["kept", "fresh"], operators=["op"], enabled=True)
    assert nudge._event("busy1") == "busy"
    assert nudge._event("empty") == "blank"
    assert nudge._event("op") == "operator"
    assert nudge._event("kept") == "idle"
    assert nudge._event("fresh") == "background"


# --------------------------------------------------------------------- #
# B2: re-nudge backoff
# --------------------------------------------------------------------- #
class _Clock(cflow2_clock.Cflow2Clock):
    def __init__(self):  # noqa: D401 - only the re-nudge state is used
        self.renudge_interval = 600.0
        self._driver_nudged = {}
        self._driver_nudge_done = {}
        self._renudge_step = {}
        # Records stay in memory, as for a clock built without a daemon
        # home (claunch-trh9f.5 added the store; claunch-trh9f.2.1).
        self.renudge_store = None
        self._renudge_saved = None

    def _driver_idle(self, scope):
        return True

    def _driver_faulted(self, scope):
        return False


def _payload(visit, asks=()):
    return {"driver": "s1", "workflow": "w", "run": "r",
            "tasks": [{"instance": f"round/settle-wait@{visit}", "label": "settle-wait"}],
            "asks": list(asks), "collections": {}, "inputs": {}}


def _nudge_times(clock, payloads, until):
    """Tick every 60 s; each payload is the run for one wait (a new visit
    after each re-nudge, as a timer loop gives). Returns the nudge times."""
    times, waits, t = [], iter(payloads), 0.0
    current = next(waits)
    while t <= until:
        notices: list = []
        clock._renudge("cwd", "s1@main", current, t, notices, False)
        if notices:
            times.append(t)
            current = next(waits, current)
        t += 60.0
    return times


def test_without_a_backoff_every_wait_waits_the_interval(monkeypatch):
    _config(monkeypatch, {})
    times = _nudge_times(_Clock(), [_payload(i) for i in range(10)], 4000)
    assert [b - a for a, b in zip(times, times[1:])][:4] == [660.0, 660.0, 660.0, 660.0]


def test_the_backoff_grows_on_the_same_node_and_caps(monkeypatch):
    _config(monkeypatch, {"cflow2_renudge": {"mode": "immediate",
                                             "backoff": {"base": 600, "factor": 2, "max": 3000}}})
    clock = _Clock()
    times = _nudge_times(clock, [_payload(i) for i in range(10)], 12000)
    # The first re-nudge is still at the interval (its first sight is t=0).
    assert times[0] == 600.0
    gaps = [b - a for a, b in zip(times, times[1:])]
    # Each wait starts at the tick after the previous nudge (+60 s).
    assert gaps[:4] == [1260.0, 2460.0, 3060.0, 3060.0]
    assert ds.resolve_notice("cflow2_renudge").fallback is False


def test_the_backoff_starts_over_when_the_run_state_moves(monkeypatch):
    _config(monkeypatch, {"cflow2_renudge": {"mode": "immediate",
                                             "backoff": {"base": 600, "factor": 2, "max": 3000}}})
    clock = _Clock()
    key = ("cwd", "s1@main")
    clock._renudge_step[key] = (("round/settle-wait",), cflow2_clock._state_mark(_payload(1)), 2)
    assert clock._renudge_wait_seconds(key, _payload(2))[0] == 3000.0
    answered = _payload(2, asks=[{"ask": "ask2-x", "instance": "round/settle-wait@2"}])
    assert clock._renudge_wait_seconds(key, answered) == (600.0, 0)
    other = {**_payload(2), "tasks": [{"instance": "round/work@9", "label": "work"}]}
    assert clock._renudge_wait_seconds(key, other) == (600.0, 0)
    # A real notice resets it too.
    clock._renudge("cwd", "s1@main", _payload(3), 0.0, [], True)
    assert key not in clock._renudge_step
