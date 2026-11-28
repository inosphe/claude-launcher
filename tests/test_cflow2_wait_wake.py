"""A probing wait that a mesh message can end early (claunch-az237.16).

``wait.wake: {from: [...], types: [...]}`` lets a mesh message delivered to
the run's driver end a probing wait before its window does: the sender is one
of ``from`` (a handle, ``landing-owner`` -- the owner of the run's last routed
landing request -- or ``parent``) or the message type is one of ``types``. On
such a message the engine measures once more: the probe holding finishes the
wait ``ok`` as usual, otherwise it finishes ``woken``. Any other message
leaves the wait running -- no outcome, so no agent choice opens.

``wait.seconds`` on a probing wait takes the same fibonacci pace as ``poll``:
the window after n timeouts in a row is ``seconds x fib(n)`` up to ``max``,
and any other outcome starts it over. A ``do`` trigger takes ``when`` the way
a ``push`` trigger does, so a ``leave`` trigger can fire only on a timeout.
"""

from __future__ import annotations

import textwrap
from datetime import datetime

import pytest

from claude_launcher.cflow2 import check, frontend, ir, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _compile(body: str):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(body))


FLOW = """
nodes:
  pick: {prompt: P}
body:
  - id: lp
    loop:
      while: "true"
      max: 4
      do:
        - id: watch
          wait:
            probe: 'check'
            poll: 60
            seconds: {seconds: 600, strategy: fibonacci, max: 1800}
            wake: {from: [landing-owner], types: [say, ask]}
            describe: landed?
          on:
            timeout:
              seq: [{continue: lp}]
              triggers: [{do: landing-nudge, at: enter}]
            woken: [pick, {break: lp}]
        - {break: lp}
"""


class Flow:
    def __init__(self, tmp_path, answers=lambda n: (1, "not yet")):
        self.kw = {"cwd": str(tmp_path), "scope": "w"}
        runtime.start(_compile(FLOW), caps={}, now=T0, **self.kw)
        self.answers = answers
        self.calls = []

    def runner(self, probe, cwd):
        self.calls.append(probe)
        return self.answers(len(self.calls))

    def tick(self, at):
        return runtime.wait_tick(at, self.runner, **self.kw)

    def state(self):
        return RunStore(**self.kw).load_state()

    def events(self, kind):
        return [e for e in RunStore(**self.kw).journal() if e.get("event") == kind]

    def owner(self, name):
        st = RunStore(**self.kw)
        with st.lock():
            state = st.load_state()
            state["landing_request"] = {"owner": name, "tip": "abc"}
            st.commit(state, [])


# --------------------------------------------------------------------------- #
# the declaration
# --------------------------------------------------------------------------- #
def test_wake_compiles_into_the_wait_and_adds_the_woken_outcome():
    chart = _compile(FLOW)
    node = next(n for n in chart.nodes.values() if n.label == "watch")
    assert node.get("wake") == {"from": ["landing-owner"], "types": ["say", "ask"]}
    assert node.get("seconds") == 600
    assert node.get("seconds_pace") == {"strategy": "fibonacci", "max": 1800}
    assert ir.OUTCOME_WOKEN in check._possible_outcomes(node)


@pytest.mark.parametrize("spec, message", [
    ("wait: {seconds: 10, wake: {types: [say]}}", "wait.wake applies to a probe"),
    ("wait: {probe: x, wake: {}}", "wait.wake needs from, types or signals"),
    ("wait: {probe: x, wake: {to: [a]}}", "wake"),
    ("wait: {seconds: {seconds: 10, strategy: fibonacci, max: 20}}",
     "wait.seconds strategy: fibonacci applies to a probe"),
])
def test_a_bad_wake_or_paced_pause_is_refused(spec, message):
    with pytest.raises(frontend.FrontendError) as exc:
        _compile(f"body:\n  id: w\n  {spec}\n")
    assert message in str(exc.value)


def test_a_do_trigger_takes_when():
    chart = _compile("""
    nodes:
      a: {prompt: A, triggers: [{do: landing-nudge, at: leave, when: "$outcome == 'timeout'"}]}
    body: a
    """)
    assert chart.node("a").get("triggers") == [
        {"do": "landing-nudge", "at": "leave", "when": "$outcome == 'timeout'"}]


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #
def test_with_no_message_the_window_times_out_paced_and_fires_the_trigger(tmp_path):
    f = Flow(tmp_path)
    ends = []
    at = T0
    for _ in range(4):
        st = f.tick(at)
        wait = (st.get("waits") or [None])[0]
        assert wait is not None and not st.get("tasks"), "no agent work while it waits"
        ends.append(wait["due"] - at)
        at = wait["due"]
        f.tick(at)  # the window ends: timeout -> trigger -> next iteration
    assert ends == [600, 600, 1200, 1800]
    queued = [t for t in f.state().get("triggers") or [] if t["do"] == "landing-nudge"]
    assert len(queued) >= 3
    assert not f.events("choose_opened") and not [
        e for e in RunStore(**f.kw).journal() if e.get("event") == "task_opened"]


def test_an_unrelated_fyi_leaves_the_wait_running(tmp_path):
    f = Flow(tmp_path)
    f.owner("s29")
    f.tick(T0)
    marked = runtime.mesh_wake([{"id": "m1", "from": "s7435", "type": "fyi"},
                                {"id": "m2", "from": "s9", "type": "ack"}],
                               T0 + 30, **f.kw)
    assert marked == []
    st = f.tick(T0 + 31)
    assert st.get("waits") and not st.get("tasks")
    assert not f.events("wait_woken")


@pytest.mark.parametrize("msg", [
    {"id": "m1", "from": "s29", "type": "fyi"},      # the landing owner, any type
    {"id": "m2", "from": "s7435", "type": "say"},    # anyone, a say
    {"id": "m3", "from": "s1", "type": "ask"},       # anyone, an ask
])
def test_a_matching_message_measures_once_more_then_opens_the_agent_branch(tmp_path, msg):
    f = Flow(tmp_path)
    f.owner("s29")
    f.tick(T0)
    polls = len(f.calls)
    marked = runtime.mesh_wake([msg], T0 + 30, **f.kw)
    assert len(marked) == 1
    st = f.tick(T0 + 30)  # the poll interval (60) has not passed: due by the wake
    assert len(f.calls) == polls + 1
    assert [t["node"] for t in st.get("tasks") or []] and not st.get("waits")
    woken = f.events("wait_woken")
    assert woken and woken[0]["from"] == msg["from"] and woken[0]["id"] == msg["id"]


def test_a_probe_that_holds_on_the_wake_finishes_ok(tmp_path):
    f = Flow(tmp_path, answers=lambda n: (1, "not yet") if n == 1 else (0, "landed"))
    f.owner("s29")
    f.tick(T0)
    runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "say"}], T0 + 10, **f.kw)
    st = f.tick(T0 + 10)
    assert not st.get("tasks") and st["status"] == "done"
    res = f.state()["result"]["watch"]
    assert res["outcome"] == "ok" and res["value"]["woken"]["from"] == "s29"


def test_landing_owner_names_nobody_before_the_request_routed(tmp_path):
    f = Flow(tmp_path)
    f.tick(T0)
    assert runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "fyi"}], T0 + 5, **f.kw) == []


def test_a_woken_window_starts_the_pace_over(tmp_path):
    f = Flow(tmp_path)
    f.owner("s29")
    at = T0
    for _ in range(2):  # two timeouts: the next window would be 1200
        st = f.tick(at)
        at = st["waits"][0]["due"]
        f.tick(at)
    assert f.state()[runtime.WAIT_SECONDS_STEPS]
    runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "say"}], at + 1, **f.kw)
    f.tick(at + 1)
    assert not f.state().get(runtime.WAIT_SECONDS_STEPS)


# --------------------------------------------------------------------------- #
# the wait entered after its answer arrived (claunch-gbja0)
# --------------------------------------------------------------------------- #
TASK_THEN_WAIT = """
nodes:
  ask: {prompt: P}
  done: {prompt: D}
body:
  - seq:
      - ask
      - id: watch
        wait:
          probe: 'check'
          poll: 60
          seconds: 600
          wake: {types: [say]}
        on:
          woken: [done]
          timeout: []
"""

#: A stamp the recorder's ``since`` (a real clock reading) always falls before.
FUTURE = "2999-01-01T00:00:00+00:00"


def _recorder(rows=()):
    """A stand-in for ``MeshManager.wake_history``: what the record holds, read
    the way the daemon reads it (at or after ``since``), and the calls kept so
    a test can see the window the entry asked for."""
    def history(session, since):
        history.calls.append((session, since))
        return [m for m in rows if str(m.get("ts") or "") >= since]
    history.calls = []
    return history


def test_a_message_that_arrived_before_the_wait_is_found_at_entry(tmp_path, monkeypatch):
    """The delivery that lands while the run is still finishing the request
    had nobody to wake. The entry reads it back out of the record and wakes
    on it -- probe measured once more, agent branch opened, no window burned."""
    history = _recorder([{"id": "m1", "from": "s29", "type": "say",
                          "body": "landing: rebase abc1234", "ts": FUTURE}])
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", history)
    f = Flow(tmp_path)
    assert history.calls, "the entry asked the record"
    session, since = history.calls[-1]
    assert session and since
    woken = f.events("wait_woken")
    assert woken and woken[0]["why"] == "entry"
    assert woken[0]["id"] == "m1" and woken[0]["from"] == "s29"
    # It carried on the type arm, and no signal is recorded with it: this wait
    # declares ``from`` and names no live sender, so the signal is narrowed to
    # nobody (claunch-az237.27) -- the same reading a delivery gives it. The
    # signal that *does* survive the lookup is the boundary test's owner arm.
    assert "signal" not in woken[0]
    st = f.tick(T0)                         # one measure, as a delivery would do
    assert st.get("tasks") and not st.get("waits")


def test_the_entry_asks_for_the_run_s_last_change_as_its_window(tmp_path, monkeypatch):
    """The window opens at the run's own last change: at a first entry that is
    still the start stamp, because this entry's commit has not landed yet."""
    history = _recorder()
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", history)
    f = Flow(tmp_path)
    _session, since = history.calls[-1]
    state = f.state()
    assert since == (state.get("updated") or state.get("started"))


def test_a_message_the_wake_does_not_name_leaves_the_entered_wait_running(tmp_path, monkeypatch):
    """Others' messages are not reflected: a ``fyi`` from a hand the wake does
    not name, and a ``say`` from nobody in ``from``, wake nothing."""
    history = _recorder([{"id": "m1", "from": "s7435", "type": "fyi",
                          "body": "landing: rebase abc", "ts": FUTURE}])
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", history)
    f = Flow(tmp_path)          # FLOW wakes on landing-owner or say/ask
    assert not f.events("wait_woken")
    st = f.tick(T0)
    assert st.get("waits") and not st.get("tasks")


def test_a_message_from_before_the_window_is_not_read(tmp_path, monkeypatch):
    """The record is read from the window, not from its beginning: a message
    stamped before the run's last change is out of it."""
    history = _recorder([{"id": "old", "from": "s29", "type": "say",
                          "body": "landing: rebase abc", "ts": "1999-01-01T00:00:00+00:00"}])
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", history)
    f = Flow(tmp_path)
    assert not f.events("wait_woken")
    assert f.tick(T0).get("waits")


def test_a_later_change_mid_task_narrows_the_window(tmp_path, monkeypatch):
    """The measured limit of the window (s7435's question): it is the run's
    last change, so a commit made while the agent works -- a deadline, a
    queued trigger -- moves it past a message that arrived before that commit,
    and the entry then does not see that message."""
    history = _recorder()
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", history)
    kw = {"cwd": str(tmp_path), "scope": "w"}
    runtime.start(_compile(TASK_THEN_WAIT), caps={}, now=T0, **kw)  # the task opens
    st = RunStore(**kw)
    with st.lock():                                  # the anchor as it stood
        state = st.load_state()
        state["updated"] = "2026-01-01T00:00:00+00:00"
        st.commit(state, [])
    with st.lock():                                  # something else commits
        state = st.load_state()
        state["note"] = "a deadline or a queued trigger"
        st.commit(state, [], touch="updated")
    runtime.report("ask", "ok", {}, now=T0 + 1, **kw)  # the wait is entered here
    _session, since = history.calls[-1]
    assert since > "2026-01-01T00:00:00+00:00"
    # a message stamped in the old window (00:00:01) is now before it
    assert since > "2026-01-01T00:00:01+00:00"


def test_with_no_record_to_read_the_entry_changes_nothing(tmp_path, monkeypatch):
    """A run with no message record (the CLI, a test) looks nothing up: the
    wait is entered exactly as before."""
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", None)
    f = Flow(tmp_path)
    assert not f.events("wait_woken")
    assert f.tick(T0).get("waits")


#: A stamp before ``r.now`` by more than the cap: ``T0`` is 1,000,000 s, so
#: the epoch itself is ~11 days earlier. The fake record has a row right after
#: it, which is what the run must not wake on.
LONG_IDLE = "1970-01-01T00:00:00+00:00"


def test_a_run_idle_past_the_cap_does_not_read_back_old_notices(tmp_path, monkeypatch):
    """``WAKE_ENTRY_MAX_AGE`` (3600 s, s7435's review): a run whose last change
    is older than that looks from *now*, so a notice it sat through does not
    wake it -- and the lookup stays bounded however long it idled."""
    history = _recorder([{"id": "old", "from": "s29", "type": "say",
                          "body": "landing: rebase abc",
                          "ts": "1970-01-01T00:00:01+00:00"}])
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", history)
    kw = {"cwd": str(tmp_path), "scope": "w"}
    runtime.start(_compile(TASK_THEN_WAIT), caps={}, now=T0, **kw)
    st = RunStore(**kw)
    with st.lock():
        state = st.load_state()
        state["updated"] = LONG_IDLE
        st.commit(state, [])
    runtime.report("ask", "ok", {}, now=T0 + 1, **kw)   # the wait is entered here
    _session, since = history.calls[-1]
    assert since != LONG_IDLE, "the cap moved the window off the idle run's stamp"
    assert datetime.fromisoformat(since).timestamp() > T0 + 1
    assert runtime.WAKE_ENTRY_MAX_AGE == 3600.0
    assert not [e for e in st.journal() if e.get("event") == "wait_woken"]


#: The boundary with claunch-az237.27 (s7435), now on the landed side of that
#: change: what a stranger's signal does, what the owner's signal does, and
#: what a type match from outside ``from`` may record.
BOUNDARY_MESSAGES = [
    # a typed signal from a sender the wait does not name -- carries nowhere
    ({"id": "stranger-signal", "from": "s7435", "type": "fyi",
      "body": "landing: rebase abc1234"}, False, None),
    # the landing owner's signal -- wakes on the signal arm, and records it
    ({"id": "own-signal", "from": "s29", "type": "fyi",
      "body": "landing: rebase abc1234"}, True, "rebase"),
    # a type match from outside ``from`` -- wakes, but carries no signal
    # (az237.27: the branch is the owner's to pick), and the entry lookup has
    # to record that the same way a delivery does
    ({"id": "type-match-stranger", "from": "s7435", "type": "say",
      "body": "landing: decline abc1234"}, True, None),
]

#: ``TASK_THEN_WAIT`` with every arm of the predicate: the landing owner's
#: hand, the say/ask types, and the typed signals.
TASK_THEN_WAKE = """
nodes:
  ask: {prompt: P}
  done: {prompt: D}
body:
  - seq:
      - ask
      - id: watch
        wait:
          probe: 'check'
          poll: 60
          seconds: 600
          wake:
            from: [landing-owner]
            types: [say, ask]
            signals: [rebase, decline]
        on:
          woken: [done]
          timeout: []
"""


def _entered(tmp_path, name: str) -> tuple[dict, RunStore]:
    """``TASK_THEN_WAKE`` started with ``s29`` the landing owner, before the
    ``ask`` task is reported -- the same starting point on both paths; each
    path then enters the wait itself."""
    kw = {"cwd": str(tmp_path / name), "scope": "w"}
    runtime.start(_compile(TASK_THEN_WAKE), caps={}, now=T0, **kw)
    store = RunStore(**kw)
    with store.lock():                          # the last routed landing request
        state = store.load_state()
        state["landing_request"] = {"owner": "s29", "tip": "abc"}
        store.commit(state, [])
    return kw, store


@pytest.mark.parametrize("msg, wakes, signal", BOUNDARY_MESSAGES)
def test_the_entry_lookup_accepts_what_a_delivery_accepts(
        tmp_path, monkeypatch, msg, wakes, signal):
    """The entry lookup and a delivery go through ``wake_matches``, so a change
    to that predicate moves both (s7435 on claunch-az237.27).

    The predicate is three arms in an OR: the type, the typed signal, and the
    sender. az237.27 narrowed the signal arm to senders the wait names; this
    test pins that narrowing on both paths, and the recording of
    ``woken.signal`` with it -- a type match from outside ``from`` wakes the
    wait without a signal, and the entry lookup has to say so too
    (claunch-gbja0).
    """
    entry_kw, store = _entered(tmp_path, "entry")
    history = _recorder([dict(msg, ts=FUTURE)])
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", history)
    runtime.report("ask", "ok", {}, now=T0 + 1, **entry_kw)   # wait is entered
    entry_events = [e for e in store.journal() if e.get("event") == "wait_woken"]

    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", None)  # no lookup on this path
    delivery_kw, delivery_store = _entered(tmp_path, "delivery")
    runtime.report("ask", "ok", {}, now=T0 + 1, **delivery_kw)  # wait is entered
    delivered = bool(runtime.mesh_wake([msg], T0 + 30, **delivery_kw))
    delivery_events = [e for e in delivery_store.journal()
                       if e.get("event") == "wait_woken"]

    assert bool(entry_events) == delivered == wakes
    assert bool(entry_events) == bool(delivery_events)
    if wakes:
        assert entry_events[0].get("signal") == signal
        assert delivery_events[0].get("signal") == signal


# --------------------------------------------------------------------------- #
# the daemon: delivery -> wake, timeout -> reminder
# --------------------------------------------------------------------------- #
class _Manager:
    def list(self):
        return []

    def get(self, name):
        raise KeyError(name)


def _clock(monkeypatch):
    from claude_launcher.daemon import cflow2_clock

    clock = cflow2_clock.Cflow2Clock(_Manager(), poll=5, probe_runner=None, threaded=False)
    monkeypatch.setattr(clock, "owns", lambda scope: True)
    return clock


LANDING_WAIT_FLOW = """
nodes:
  pick: {prompt: P}
body:
  - id: lp
    loop:
      while: "true"
      max: 10000
      do:
        - id: landing-watch
          wait:
            probe: 'check'
            poll: 60
            seconds: 600
          on:
            ok: {break: lp}
            timeout: {continue: lp}
"""


class _Notified:
    """A session that only remembers what the daemon showed its person."""

    def __init__(self):
        self.shown = []

    def notify(self, text, ttl=None, level="info"):
        self.shown.append((text, level))
        return 1


def _landing_clock(monkeypatch, session):
    from claude_launcher.daemon import cflow2_clock

    class M:
        def list(self):
            return []

        def get(self, name):
            return session

    clock = cflow2_clock.Cflow2Clock(M(), poll=5, probe_runner=None, threaded=False)
    monkeypatch.setattr(clock, "owns", lambda scope: True)
    return clock


def test_a_landing_wait_that_stands_tells_the_person_at_the_session(tmp_path, monkeypatch):
    """claunch-az237.20: 상한이 없어진 대신 사람이 시한이다. 30분이 지나면
    세션을 보고 있는 사람에게 카드가 오르고, 그 뒤로는 2시간마다 한 번이다.
    런은 멈추지 않고, 에이전트의 터미널에는 아무것도 타자되지 않는다."""
    kw = {"cwd": str(tmp_path), "scope": "m"}
    runtime.start(_compile(LANDING_WAIT_FLOW), caps={}, now=T0, **kw)
    runtime.wait_tick(T0, lambda p, c: (1, "not yet"), **kw)
    session = _Notified()
    clock = _landing_clock(monkeypatch, session)
    assert clock.landing_wait_notices(str(tmp_path), "m", T0) == 0   # the window starts here
    assert session.shown == []
    assert clock.landing_wait_notices(str(tmp_path), "m", T0 + 1799) == 0
    assert clock.landing_wait_notices(str(tmp_path), "m", T0 + 1800) == 1
    assert len(session.shown) == 1 and session.shown[0][1] == "warn"
    text = session.shown[0][0]
    assert "착지 대기 30분" in text and "런은 멈추지 않고" in text
    # the interval holds until the next two hours are up
    assert clock.landing_wait_notices(str(tmp_path), "m", T0 + 1800 + 7199) == 0
    assert clock.landing_wait_notices(str(tmp_path), "m", T0 + 1800 + 7200) == 1
    # and nothing was typed into the run: the wait is still the only thing standing
    st = runtime.status(now=T0 + 9000, tick=False, **kw)
    assert st["waits"] and not st["tasks"] and not st["choices"]


def test_no_card_without_a_landing_wait(tmp_path, monkeypatch):
    kw = {"cwd": str(tmp_path), "scope": "m"}
    runtime.start(_compile("nodes:\n  pick: {prompt: P}\nbody: [pick]"), caps={}, now=T0, **kw)
    session = _Notified()
    clock = _landing_clock(monkeypatch, session)
    assert clock.landing_wait_notices(str(tmp_path), "m", T0 + 9999) == 0
    assert session.shown == []


def test_wake_signal_reads_only_the_first_line():
    """신호는 첫 줄에만 있다: 본문 어디에나 있는 `landing:` 낱말은 신호가 아니다."""
    from claude_launcher.cflow2 import runtime as rt

    assert rt.wake_signal({"body": "landing: rebase abc\n나머지"}) == "rebase"
    assert rt.wake_signal({"body": "  Landing: REMEASURE abc"}) == "remeasure"
    assert rt.wake_signal({"body": "안내: landing: rebase abc"}) is None
    assert rt.wake_signal({"body": "머지했다"}) is None
    assert rt.wake_signal({}) is None


def test_the_clock_offers_a_delivery_to_the_runs_of_its_session(tmp_path, monkeypatch):
    f = Flow(tmp_path)
    f.owner("s29")
    f.tick(T0)
    clock = _clock(monkeypatch)
    clock.mesh_delivered("other", [{"id": "m0", "from": "s29", "type": "say"}])
    clock.mesh_delivered("w", [{"id": "m1", "from": "s7", "type": "fyi"}])
    assert clock.wake_waits([str(tmp_path)], T0 + 5) == []
    clock.mesh_delivered("w", [{"id": "m2", "from": "s29", "type": "fyi"}])
    marked = clock.wake_waits([str(tmp_path)], T0 + 6)
    assert len(marked) == 1 and marked[0].startswith("w@")
    assert clock.wake_waits([str(tmp_path)], T0 + 7) == []  # drained


def test_the_mesh_tells_its_hooks_what_it_typed_in():
    from claude_launcher.daemon import mesh as mesh_mod

    got = []
    mgr = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    mgr.delivered_hooks = [lambda s, msgs: got.append((s, msgs)),
                           lambda s, msgs: 1 / 0]  # a failing hook is logged

    class M:
        session, handle = "w", "w"
    # the body travels with the message: its first line is where a typed
    # signal lives (claunch-az237.20)
    mgr._note_delivered(M(), [{"id": "m1", "from": "s29", "type": "say",
                               "body": "landing: rebase abc"}])
    assert got == [("w", [{"id": "m1", "from": "s29", "type": "say",
                           "body": "landing: rebase abc"}])]


class _Mesh:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send(self, name, sender, to, body, *, type="say", **kw):
        if self.fail:
            raise RuntimeError("member gone")
        self.sent.append((name, sender, to, body, type))
        return {"id": "msg-1"}


def _trig(**req):
    return {"do": "landing-nudge", "landing": {
        "request": {"owner": "s29", "tip": "abc123", "issues": ["claunch-x"], **req},
        "nudge": 2, "mesh": "claunch", "issue": "claunch-x"}}


def test_the_daemon_reminder_goes_to_the_owner_as_a_nudge():
    import asyncio

    from claude_launcher.daemon import cflow2_triggers as trig_mod

    mesh = _Mesh()
    ok, detail = asyncio.run(trig_mod.landing_nudge(mesh, "s7", _trig()))
    assert ok and "s29" in detail
    name, sender, to, body, kind = mesh.sent[0]
    assert (name, sender, to, kind) == ("claunch", "s7", "s29", "nudge")
    assert body.splitlines()[0] == \
        "s7 -> s29 [nudge] claunch-x in_review — LANDING REQUEST @ abc123."
    assert "2번째 재촉" in body.splitlines()[1]


@pytest.mark.parametrize("trig, mesh, why", [
    (_trig(failure="no merge target"), _Mesh(), "not queued"),
    ({"do": "landing-nudge", "landing": {"request": {}, "mesh": "claunch"}}, _Mesh(),
     "not routed"),
    (_trig(), None, "no mesh"),
    (_trig(), _Mesh(fail=True), "not sent"),
])
def test_the_daemon_reminder_says_why_it_was_not_sent(trig, mesh, why):
    import asyncio

    from claude_launcher.daemon import cflow2_triggers as trig_mod

    ok, detail = asyncio.run(trig_mod.landing_nudge(mesh, "s7", trig))
    assert not ok and why in detail


def test_a_landing_nudge_trigger_records_the_request_and_counts_reminders(tmp_path):
    f = Flow(tmp_path)
    st = RunStore(**f.kw)
    with st.lock():
        state = st.load_state()
        state["landing_request"] = {"owner": "s29", "tip": "abc", "trigger_id": "r/t1"}
        st.commit(state, [])
    at = T0
    for _ in range(2):
        s = f.tick(at)
        at = s["waits"][0]["due"]
        f.tick(at)
    recs = [t for t in f.state().get("triggers") or [] if t["do"] == "landing-nudge"]
    assert [r["landing"]["nudge"] for r in recs] == [1, 2]
    assert recs[0]["landing"]["request"]["owner"] == "s29"


# --------------------------------------------------------------------------- #
# the loop around it: the limit and its self-answer still stand
# --------------------------------------------------------------------------- #
LIMITED = FLOW.replace("      max: 4\n", "      max: 2\n      self_answer: {probe: 'landed', describe: is it landed}\n")


def test_the_limit_stands_after_the_paced_windows_and_self_answer_reopens_it(tmp_path):
    kw = {"cwd": str(tmp_path), "scope": "w"}
    runtime.start(_compile(LIMITED), caps={}, now=T0, **kw)
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    at = T0
    for _ in range(2):
        st = runtime.wait_tick(at, probe, **kw)
        at = st["waits"][0]["due"]
        st = runtime.wait_tick(at, probe, **kw)
    assert not st.get("waits") and st.get("loop_limits"), st.get("status")
    # a message during the limit marks nothing: no wait stands to end
    assert runtime.mesh_wake([{"id": "m", "from": "s29", "type": "say"}], at + 1, **kw) == []
    # the driver, woken by that message, answers the limit with the machine's check
    with pytest.raises(runtime.FlowError):
        runtime.self_extend_loop(None, reason="merge notice", runner=probe, now=at + 2, **kw)
    st = runtime.self_extend_loop(None, reason="merge notice", now=at + 3,
                                  runner=lambda p, cwd: (0, "landed"), **kw)
    st = runtime.wait_tick(at + 3, probe, **kw)
    assert st.get("waits") and not st.get("loop_limits")


# --------------------------------------------------------------------------- #
# improv-worker-v2's await loop (the definition as packaged)
# --------------------------------------------------------------------------- #
def _worker_watch(tmp_path):
    """The packaged ``landing-watch-loop`` with its surroundings stubbed."""
    import json

    import yaml

    from test_cflow2_improv_worker import V2, _watch_flow

    loop, _attempt, _choose, _chart = _watch_flow()
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    flow = json.loads(json.dumps({
        "cflow": 2, "name": "watch-flow",
        "inputs": {"relation": doc["inputs"]["relation"]},
        "returns": {"ok": {}},
        "body": [{"id": "submit", "loop": {"while": "true", "max": 5, "do": [
            {"id": "request-cycle", "loop": {"while": "true", "max": 5, "do": [
                loop, "stub-landed", {"break": "request-cycle"}]}},
            {"break": "submit"}]}}, {"return": "ok"}]},
        ensure_ascii=False))
    nodes = {"stub-landed": {"prompt": "landed"}, "stub-declined": {"prompt": "declined"}}
    for name in ("landed", "rebase", "remeasure", "declined", "reopen"):
        nodes[f"stub-{name}"] = {"prompt": name}
    flow["nodes"] = nodes
    kw = {"cwd": str(tmp_path), "scope": "m"}
    runtime.start(frontend.compile_text(json.dumps(flow, ensure_ascii=False)),
                  caps={}, now=T0, **kw)
    st = RunStore(**kw)
    with st.lock():
        state = st.load_state()
        state["landing_request"] = {"owner": "s29", "tip": "abc", "trigger_id": "r/t1"}
        st.commit(state, [])
    return kw


def test_a_queued_request_waits_with_no_agent_choice_and_no_reminder(tmp_path):
    """claunch-az237.20: 요청 nudge 뒤의 대기는 상한도, 반복 재촉도 없다.

    창이 닫히면 데몬은 대해 같은 wait를 다시 열 뿐이고(트리거 없음), 착지
    수신자의 메시지가 와야 선택이 열린다. 사람 알림은 데몬 카드의 몫이다
    (daemon/cflow2_clock.landing_wait_notices)."""
    kw = _worker_watch(tmp_path)
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    st = runtime.wait_tick(T0, probe, **kw)
    assert [w["node"] for w in st["waits"]] and not st["tasks"] and not st["choices"]
    assert st["waits"][0]["wake"] == {"from": ["landing-owner"], "types": ["say", "ask"],
                                      "signals": ["landed", "rebase", "remeasure", "decline"]}
    due = st["waits"][0]["due"]
    assert due - T0 == 600
    st = runtime.wait_tick(due, probe, **kw)
    assert st["waits"] and not st["tasks"] and not st["choices"]
    # no reminder is queued for the owner: the repeat nudge is gone
    trig = [t for t in RunStore(**kw).load_state().get("triggers") or []
            if t["do"] == "landing-nudge"]
    assert trig == []
    # an unrelated fyi: still nothing for the agent
    assert runtime.mesh_wake([{"id": "f", "from": "s7", "type": "fyi"}], due + 5, **kw) == []
    st = runtime.wait_tick(due + 5, probe, **kw)
    assert st["waits"] and not st["choices"]
    # the owner answers: measured once more, still not landed -> the branches
    assert runtime.mesh_wake([{"id": "a", "from": "s29", "type": "fyi"}], due + 6, **kw)
    st = runtime.wait_tick(due + 6, probe, **kw)
    assert not st["waits"]
    assert [c["label"] for c in st["choices"]] == ["await-landing"]


def test_a_say_from_anyone_reopens_the_branches(tmp_path):
    kw = _worker_watch(tmp_path)
    runtime.wait_tick(T0, lambda p, cwd: (1, "not yet"), **kw)
    assert runtime.mesh_wake([{"id": "s", "from": "s7435", "type": "say"}], T0 + 9, **kw)
    st = runtime.wait_tick(T0 + 9, lambda p, cwd: (1, "not yet"), **kw)
    assert [c["label"] for c in st["choices"]] == ["await-landing"]


def test_a_typed_signal_skips_the_choice(tmp_path):
    """첫 줄 `landing: rebase <sha>`는 신호로 갈래를 열고 선택을 열지 않는다
    (claunch-az237.20). 유형이 fyi여도 신호가 있으면 깨운다."""
    kw = _worker_watch(tmp_path)
    runtime.wait_tick(T0, lambda p, cwd: (1, "not yet"), **kw)
    assert runtime.mesh_wake([{"id": "b", "from": "s29", "type": "fyi",
                               "body": "landing: rebase deadbeef\n자유 문장"}], T0 + 3, **kw)
    st = runtime.wait_tick(T0 + 3, lambda p, cwd: (1, "not yet"), **kw)
    assert not st["choices"] and not st["tasks"]
    assert st["waits"], "the rebase branch must re-enter the watch after submit"
    woken = [e for e in runtime.journal(**kw) if e["event"] == "wait_woken"]
    assert woken and woken[-1]["signal"] == "rebase"


def test_a_decline_signal_reaches_the_decline_branch(tmp_path):
    kw = _worker_watch(tmp_path)
    runtime.wait_tick(T0, lambda p, cwd: (1, "not yet"), **kw)
    assert runtime.mesh_wake([{"id": "c", "from": "s29", "type": "fyi",
                               "body": "landing: decline 이번 배치에는 싣지 않는다"}],
                             T0 + 3, **kw)
    st = runtime.wait_tick(T0 + 3, lambda p, cwd: (1, "not yet"), **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-declined"], st
    assert not st["choices"]


def test_a_signal_from_outside_from_leaves_the_watch_running(tmp_path):
    """claunch-az237.27: signals가 from과 함께 선언되면 신호는 from의 발신자에서만
    인정한다. 다른 세션의 첫 줄 `landing: decline`은 대기를 깨지도, 재작업 갈래를
    열지도 않는다 — 그 갈래는 재작업 예산과 사람 게이트를 쓴다."""
    kw = _worker_watch(tmp_path)
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    st = runtime.wait_tick(T0, probe, **kw)
    due = st["waits"][0]["due"]
    assert runtime.mesh_wake([{"id": "x", "from": "s7435", "type": "fyi",
                               "body": "landing: decline 이번 배치에는 싣지 않는다"}],
                             due + 3, **kw) == []
    st = runtime.wait_tick(due + 3, probe, **kw)
    assert [w["node"] for w in st["waits"]] and not st["tasks"] and not st["choices"]
    assert not [e for e in runtime.journal(**kw) if e["event"] == "wait_woken"]


def test_the_landing_owner_signal_still_reaches_the_decline_branch(tmp_path):
    """from이 가리키는 발신자(landing-owner)의 같은 신호는 지금처럼 깨운다."""
    kw = _worker_watch(tmp_path)
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    st = runtime.wait_tick(T0, probe, **kw)
    due = st["waits"][0]["due"]
    assert runtime.mesh_wake([{"id": "c", "from": "s29", "type": "fyi",
                               "body": "landing: decline 이번 배치에는 싣지 않는다"}],
                             due + 3, **kw)
    st = runtime.wait_tick(due + 3, probe, **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-declined"], st
    assert not st["choices"]


def test_a_types_match_from_outside_from_carries_no_signal(tmp_path):
    """claunch-az237.27: types로 매치된 메시지의 첫 줄도 from의 발신자에서만
    신호로 실린다. outsider의 `say` + `landing: decline`은 대기를 깨우지만
    (types의 뜻은 그대로) woken.signal을 싣지 않아 재작업 갈래를 열지 못하고
    await-landing으로 간다 — 리뷰어가 `say` 경로로 재현한 구멍이다."""
    kw = _worker_watch(tmp_path)
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    runtime.wait_tick(T0, probe, **kw)
    assert runtime.mesh_wake([{"id": "t", "from": "s7435", "type": "say",
                               "body": "landing: decline 이번 배치에는 싣지 않는다"}],
                             T0 + 9, **kw)
    woken = [e for e in runtime.journal(**kw) if e["event"] == "wait_woken"]
    assert woken and "signal" not in woken[-1], woken
    st = runtime.wait_tick(T0 + 9, probe, **kw)
    assert [c["label"] for c in st["choices"]] == ["await-landing"]
    assert not st["tasks"]


def test_the_landing_owner_say_carries_its_signal(tmp_path):
    """from의 발신자가 보낸 같은 `say`는 신호를 싣고 재작업 갈래로 간다."""
    kw = _worker_watch(tmp_path)
    probe = lambda p, cwd: (1, "not yet")  # noqa: E731
    runtime.wait_tick(T0, probe, **kw)
    assert runtime.mesh_wake([{"id": "t2", "from": "s29", "type": "say",
                               "body": "landing: decline 이번 배치에는 싣지 않는다"}],
                             T0 + 9, **kw)
    woken = [e for e in runtime.journal(**kw) if e["event"] == "wait_woken"]
    assert woken and woken[-1]["signal"] == "decline", woken
    st = runtime.wait_tick(T0 + 9, probe, **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-declined"]
    assert not st["choices"]


def test_a_wake_without_from_keeps_the_sender_blind_signal(tmp_path):
    """from이 비어 있으면 신호는 지금처럼 보낸 세션을 보지 않는다."""
    chart = _compile("""
    nodes:
      pick: {prompt: P}
    body:
      - id: watch
        wait: {probe: 'check', poll: 60, seconds: 600, wake: {signals: [decline]}}
        on:
          woken: [pick]
    """)
    kw = {"cwd": str(tmp_path), "scope": "w"}
    runtime.start(chart, caps={}, now=T0, **kw)
    runtime.wait_tick(T0, lambda p, cwd: (1, "not yet"), **kw)
    assert runtime.mesh_wake([{"id": "z", "from": "s7435", "type": "fyi",
                               "body": "landing: decline 사유"}], T0 + 5, **kw)
    st = runtime.wait_tick(T0 + 5, lambda p, cwd: (1, "not yet"), **kw)
    assert [t["label"] for t in st["tasks"]] == ["pick"]


def test_probe_exit_0_goes_to_the_landed_path_without_a_choice(tmp_path):
    kw = _worker_watch(tmp_path)
    st = runtime.wait_tick(T0 + 1, lambda p, cwd: (0, "landed"), **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-landed"] and not st["choices"]


def test_the_agent_queued_nudge_is_counted_once_and_no_daemon_trigger_is_queued(tmp_path):
    """에이전트가 보낸 요청 nudge는 한 번 세어지고(재촉 순번 기록), 데몬은 그
    뒤로 재촉 트리거를 세우지 않는다(claunch-az237.20)."""
    kw = {"cwd": str(tmp_path), "scope": "m"}
    import json

    import yaml

    from test_cflow2_improv_worker import V2

    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    node = {k: v for k, v in doc["nodes"]["landing-nudge"].items()
            if k in ("title", "prompt", "done_when", "effects", "returns")}
    flow = {"cflow": 2, "name": "nudge-count", "returns": {"ok": {}},
            "nodes": {"landing-nudge": node}, "body": ["landing-nudge", {"return": "ok"}]}
    runtime.start(frontend.compile_text(json.dumps(flow, ensure_ascii=False)),
                  caps={}, now=T0, **kw)
    st = RunStore(**kw)
    with st.lock():
        state = st.load_state()
        state["landing_request"] = {"owner": "s29", "tip": "abc", "trigger_id": "r/t1"}
        st.commit(state, [])
    st = runtime.status(now=T0, tick=False, **kw)
    iid = [t for t in st["tasks"] if t["label"] == "landing-nudge"][0]["instance"]
    runtime.report(iid, value={"route": "queued"}, now=T0, **kw)
    nudges = (RunStore(**kw).load_state().get(runtime.LANDING_NUDGES) or {}).get("r/t1")
    assert nudges == 1
    assert [t for t in RunStore(**kw).load_state().get("triggers") or []
            if t["do"] == "landing-nudge"] == []


def test_the_watch_probes_ask_only_landed_and_confirm_landed_asks_clean():
    import yaml

    from test_cflow2_improv_worker import V2, _find_id, _watch_flow

    loop, attempt, _choose, _chart = _watch_flow()
    watch = _find_id(attempt["try"], "landing-watch")
    # no cap to extend: the loop's max is a value it never reaches, and a
    # self_answer would read as a cap that does exist (claunch-az237.20)
    assert "self_answer" not in loop["loop"]
    assert loop["loop"]["max"] >= 10000
    assert watch["wait"]["probe"] == "claunch gate landed-check --landing"
    # landed-wait (confirm-landed) is the one that also asks for a clean tree
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    probes = []

    def walk(x):
        if isinstance(x, dict):
            if isinstance(x.get("probe"), str):
                probes.append(x["probe"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(doc)
    assert probes.count("claunch gate landed-check --landing --require-clean") == 1
