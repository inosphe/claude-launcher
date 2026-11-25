"""Fibonacci wait pacing (claunch-az237.15).

A choose option's ``interval`` and a wait's ``poll`` take either a number
(uniform, as before) or ``{seconds, strategy: uniform|fibonacci, max}``. A
fibonacci interval is ``seconds x 1, 1, 2, 3, 5, ...`` up to ``max``: for a
choice it grows over the takes of the option in a row, for a probe over the
polls in a row that answered the same (exit code, output tail). Another
option taken, a different probe answer, or a person's act on the run brings
it back to ``seconds``. The step lives in the run state, so a daemon restart
(which reloads that state) keeps it.

The last section drives improv-worker-v2's own ``await`` loop and
``landed-wait`` and pins the numbers its comments quote: nudges at 0, 600,
1200 and 2400 s with the loop limit standing at 2400 s -- the same hand-over
point as the uniform 600 s x 5 it replaced -- and 291 probe calls in the
24 h wait (1440 at a uniform 60 s).
"""

from __future__ import annotations

import json
import textwrap

import pytest
import yaml

from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore

from test_cflow2_improv_worker import V2, _await_flow, _find_id  # noqa: E402

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _compile(body: str):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(body))


def _ir(chart) -> str:
    """The compiled nodes -- what the runtime reads."""
    return json.dumps(chart.to_dict()["nodes"], sort_keys=True)


# --------------------------------------------------------------------------- #
# the sequence
# --------------------------------------------------------------------------- #
def test_fibonacci_grows_by_the_sequence_and_stops_at_max():
    pace = {"strategy": "fibonacci", "max": 1800}
    got = [runtime.paced_seconds(600, pace, n) for n in range(0, 8)]
    assert got == [600, 600, 600, 1200, 1800, 1800, 1800, 1800]
    wide = {"strategy": "fibonacci", "max": 10 ** 6}
    assert [runtime.paced_seconds(60, wide, n) for n in range(1, 9)] == \
        [60, 60, 120, 180, 300, 480, 780, 1260]


def test_without_a_pace_the_interval_is_the_base_at_every_step():
    assert {runtime.paced_seconds(600, None, n) for n in range(0, 10)} == {600.0}


# --------------------------------------------------------------------------- #
# the declaration
# --------------------------------------------------------------------------- #
CHOOSE = """
nodes:
  a: {prompt: A}
body:
  choose:
    chooser: agent
    options:
      go: {then: [a], interval: %s}
      other: {then: [a]}
"""

WAIT = """
nodes:
  a: {prompt: A}
body:
  seq:
    - wait: {probe: "check-it", poll: %s}
    - a
"""


@pytest.mark.parametrize("src", [CHOOSE, WAIT])
def test_a_number_and_strategy_uniform_compile_to_the_same_ir(src):
    """The uniform path does not move: a plain number and an explicit
    ``strategy: uniform`` give one IR, with no pacing key in it."""
    plain = _compile(src % "60")
    uniform = _compile(src % "{seconds: 60, strategy: uniform}")
    omitted = _compile(src % "{seconds: 60}")
    assert _ir(plain) == _ir(uniform) == _ir(omitted)
    assert '"pace"' not in _ir(plain) and "poll_pace" not in _ir(plain)


def test_fibonacci_adds_the_pace_beside_the_base_seconds():
    chart = _ir(_compile(CHOOSE % "{seconds: 600, strategy: fibonacci, max: 1800}"))
    assert '"interval": 600' in chart
    assert '"pace": {"max": 1800, "strategy": "fibonacci"}' in chart
    chart = _ir(_compile(WAIT % "{seconds: 60, strategy: fibonacci, max: 300}"))
    assert '"poll": 60' in chart
    assert '"poll_pace": {"max": 300, "strategy": "fibonacci"}' in chart


@pytest.mark.parametrize("value, message", [
    ("{seconds: 60, strategy: fibonacci}", "needs max"),
    ("{seconds: 60, strategy: fibonacci, max: 30}", "must not be below seconds"),
    ("{seconds: 60, strategy: uniform, max: 300}", "applies to strategy: fibonacci"),
    ("{seconds: 60, strategy: golden, max: 300}", "strategy must be one of"),
    ("{strategy: fibonacci, max: 300}", "needs seconds"),
    ("{seconds: 60, strategy: fibonacci, max: 300, every: 2}", "every"),
])
def test_a_bad_pace_is_refused(value, message):
    with pytest.raises(frontend.FrontendError, match=message):
        _compile(WAIT % value)


def test_fibonacci_does_not_pace_a_batched_window_or_a_plain_pause():
    with pytest.raises(frontend.FrontendError, match="batched window"):
        _compile("""
            collections:
              q:
                kind: queue
                key: id
                item: {id: str}
                status: {initial: requested, values: [requested, done]}
            nodes:
              a: {prompt: A}
            body:
              choose:
                chooser: agent
                options:
                  go:
                    then: [a]
                    interval: {seconds: 60, strategy: fibonacci, max: 300}
                    batch: {collection: q, status: requested, size: 3}
            """)
    with pytest.raises(frontend.FrontendError, match="applies to a probe"):
        _compile("""
            nodes:
              a: {prompt: A}
            body:
              seq:
                - wait: {seconds: 30, poll: {seconds: 5, strategy: fibonacci, max: 20}}
                - a
            """)


# --------------------------------------------------------------------------- #
# a paced choice
# --------------------------------------------------------------------------- #
LOOP = """
nodes:
  step: {prompt: S}
  done: {prompt: D}
body:
  loop:
    while: "true"
    max: 20
    do:
      id: pick
      choose:
        chooser: agent
        options:
          again: {then: [step], interval: %s}
          other: {then: [step]}
"""


class Loop:
    def __init__(self, tmp_path, interval):
        self.kw = {"cwd": str(tmp_path), "scope": "p"}
        runtime.start(_compile(LOOP % interval), caps={}, now=T0, **self.kw)

    def take(self, option, now, caller="agent"):
        """Pick ``option`` at ``now``; when it is held, let the clock release
        it. Returns the time it was taken."""
        st = runtime.select(None, option, "why", caller=caller, now=now, **self.kw)
        at = now
        if st.get("held"):
            at = st["held"]["opens_at"]
            st = runtime.wait_tick(at, None, **self.kw)
        task = [t for t in st["tasks"] if t["label"] == "step"]
        assert task, st.get("tasks")
        runtime.report(task[0]["instance"], now=at, **self.kw)
        return at


def test_a_paced_option_taken_in_a_row_waits_by_the_sequence(tmp_path):
    d = Loop(tmp_path, "{seconds: 600, strategy: fibonacci, max: 1800}")
    times = [d.take("again", T0)]
    for _ in range(5):
        times.append(d.take("again", times[-1] + 1))
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert gaps == [600, 600, 1200, 1800, 1800]


def test_a_uniform_option_waits_the_same_every_time(tmp_path):
    d = Loop(tmp_path, "600")
    times = [d.take("again", T0)]
    for _ in range(4):
        times.append(d.take("again", times[-1] + 1))
    assert [b - a for a, b in zip(times, times[1:])] == [600, 600, 600, 600]


def test_another_option_starts_the_paced_one_over(tmp_path):
    d = Loop(tmp_path, "{seconds: 600, strategy: fibonacci, max: 1800}")
    t = d.take("again", T0)
    t = d.take("again", t + 1)
    t = d.take("again", t + 1)          # third in a row: the next gap is 1200
    st = runtime.status(now=t + 1, tick=False, **d.kw)
    opt = next(o for o in st["choices"][0]["options"] if o["name"] == "again")
    assert opt["interval_now"] == 1200
    t = d.take("other", t + 5)          # a new wait
    st = runtime.status(now=t + 1, tick=False, **d.kw)
    opt = next(o for o in st["choices"][0]["options"] if o["name"] == "again")
    assert opt["interval_now"] == 600
    t2 = d.take("again", t + 1)
    t3 = d.take("again", t2 + 1)
    assert t3 - t2 == 600, "the first window after another option is the base one"


def test_the_step_is_in_the_run_state_so_a_restart_keeps_it(tmp_path):
    """The daemon keeps no copy: every call loads the run state from disk,
    so the step survives a restart exactly as ``windows`` does."""
    d = Loop(tmp_path, "{seconds: 600, strategy: fibonacci, max: 1800}")
    t = d.take("again", T0)
    t = d.take("again", t + 1)
    t = d.take("again", t + 1)
    state = RunStore(str(tmp_path), "p").load_state()
    steps = state[runtime.WINDOW_STEPS]
    assert list(steps.values()) == [3]
    assert d.take("again", t + 1) - t == 1200


# --------------------------------------------------------------------------- #
# a paced probe
# --------------------------------------------------------------------------- #
class Probe:
    def __init__(self, tmp_path, poll, answers, extra=""):
        self.kw = {"cwd": str(tmp_path), "scope": "w"}
        src = WAIT % poll if not extra else extra % poll
        runtime.start(_compile(src), caps={}, now=T0, **self.kw)
        self.answers = answers
        self.calls = []

    def runner(self, probe, cwd):
        self.calls.append(self.at)
        return self.answers(len(self.calls))

    def run(self, until):
        """Tick at each due poll until ``until`` (or the wait ends)."""
        self.at = T0
        while self.at < until:
            st = runtime.wait_tick(self.at, self.runner, **self.kw)
            waits = st.get("waits") or []
            if not waits:
                return st
            self.at = self.calls[-1] + waits[0].get("poll_now", waits[0]["poll"])
        return st


def test_the_same_answer_in_a_row_grows_the_poll(tmp_path):
    p = Probe(tmp_path, "{seconds: 60, strategy: fibonacci, max: 300}",
              lambda n: (1, "not yet: origin/master does not contain merge abc"))
    p.run(T0 + 2000)
    gaps = [b - a for a, b in zip(p.calls, p.calls[1:])]
    assert gaps[:7] == [60, 60, 120, 180, 300, 300, 300]


def test_a_changed_output_brings_the_poll_back_to_the_base(tmp_path):
    """The key is (exit code, output tail): the same exit code with another
    output starts over too."""
    def answers(n):
        return (1, "not yet: the working tree is not clean" if n < 5
                else "not yet: origin/master does not contain merge abc")
    p = Probe(tmp_path, "{seconds: 60, strategy: fibonacci, max: 300}", answers)
    p.run(T0 + 1200)
    gaps = [b - a for a, b in zip(p.calls, p.calls[1:])]
    # polls 1-4 the same, 5 differs: the gap after poll 5 is the base again
    assert gaps[:6] == [60, 60, 120, 180, 60, 60]


def test_a_changed_exit_code_brings_the_poll_back_to_the_base(tmp_path):
    def answers(n):
        return (2 if n == 4 else 1, "same words")
    p = Probe(tmp_path, "{seconds: 60, strategy: fibonacci, max: 300}", answers)
    p.run(T0 + 900)
    gaps = [b - a for a, b in zip(p.calls, p.calls[1:])]
    assert gaps[:5] == [60, 60, 120, 60, 60]


def test_a_probe_whose_output_always_changes_polls_as_uniform(tmp_path):
    p = Probe(tmp_path, "{seconds: 60, strategy: fibonacci, max: 300}",
              lambda n: (1, f"not yet, checked at {n}"))
    p.run(T0 + 600)
    assert {b - a for a, b in zip(p.calls, p.calls[1:])} == {60}


def test_the_poll_step_is_in_the_wait_frame_so_a_restart_keeps_it(tmp_path):
    p = Probe(tmp_path, "{seconds: 60, strategy: fibonacci, max: 300}",
              lambda n: (1, "not yet"))
    p.run(T0 + 250)   # polls at 0, 60, 120, 240
    frames = [i["frame"] for i in RunStore(str(tmp_path), "w").load_state()["inst"].values()
              if "poll_step" in (i.get("frame") or {})]
    assert [f["poll_step"] for f in frames] == [4]
    st = runtime.status(now=T0 + 250, tick=False, **p.kw)
    assert st["waits"][0]["poll_now"] == 180      # 60 x fib(4)


PERSON = """
inputs:
  note: {type: string, default: "", set_by: [user]}
nodes:
  a: {prompt: A}
body:
  seq:
    - wait: {probe: "check-it", poll: %s}
    - a
"""


def test_a_persons_act_brings_the_poll_back_to_the_base(tmp_path):
    p = Probe(tmp_path, "{seconds: 60, strategy: fibonacci, max: 300}",
              lambda n: (1, "not yet"), extra=PERSON)
    p.run(T0 + 250)   # step 4: the next poll would be 180 s later
    st = runtime.status(now=T0 + 250, tick=False, **p.kw)
    assert st["waits"][0]["poll_now"] == 180
    runtime.set_input("note", "look now", caller="user", now=T0 + 260, **p.kw)
    st = runtime.status(now=T0 + 261, tick=False, **p.kw)
    assert st["waits"][0]["poll_now"] == 60
    resets = [e for e in runtime.journal(**p.kw) if e["event"] == "wait_reset"]
    assert resets and resets[-1]["why"] == "person"


# --------------------------------------------------------------------------- #
# improv-worker-v2: the await loop and landed-wait as defined
# --------------------------------------------------------------------------- #
def _nudge_times(chart, tmp_path):
    """Drive the await loop with no answer from above: nudge every time it
    is offered; returns the times landing-nudge ran and when the loop limit
    stood."""
    kw = {"cwd": str(tmp_path), "scope": "m"}
    runtime.start(chart, caps={}, now=T0, **kw)
    now, times = T0, []
    for _ in range(20):
        st = runtime.status(now=now, tick=False, **kw)
        if st.get("loop_limits"):
            return times, now
        st = runtime.select(None, "nudge", "no answer yet", now=now, **kw)
        if st.get("held"):
            now = st["held"]["opens_at"]
            st = runtime.wait_tick(now, None, **kw)
        task = [t for t in st["tasks"] if t["label"] == "landing-nudge"]
        assert task, st
        times.append(now - T0)
        runtime.report(task[0]["instance"], now=now, **kw)
    raise AssertionError("the await loop never reached its limit")


def test_the_await_loop_hands_over_at_the_same_point_as_uniform_did(tmp_path):
    """d1 of the plan: a nudge past the hand-over point is left out, not
    shortened -- the loop max is 4, so the last nudge is at 2400 s and the
    loop limit stands there, as with the old 600 s x 5."""
    loop, chart = _await_flow()
    nudge = loop["loop"]["do"]["choose"]["options"]["nudge"]
    assert nudge["interval"] == {"seconds": 600, "strategy": "fibonacci", "max": 1800}
    assert loop["loop"]["max"] == 4
    times, limit_at = _nudge_times(chart, tmp_path / "fib")
    assert times == [0, 600, 1200, 2400]
    assert limit_at - T0 == 2400

    # the uniform 600 s x 5 it replaced
    loop["loop"]["max"] = 5
    nudge["interval"] = 600
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    nodes = {"landing-nudge": {k: v for k, v in doc["nodes"]["landing-nudge"].items()
                               if k in ("title", "prompt", "done_when", "effects")}}
    for name, opt in loop["loop"]["do"]["choose"]["options"].items():
        if name != "nudge":
            nodes[f"stub-{name}"] = {"prompt": name}
    nodes["stub-watch-landed"] = {"prompt": "landed"}  # _await_flow's watch stub
    flow = {"cflow": 2, "name": "await-flow",
            "inputs": {"relation": doc["inputs"]["relation"]},
            "returns": {"ok": {}}, "nodes": nodes, "body": [loop]}
    uniform = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    times, limit_at = _nudge_times(uniform, tmp_path / "uniform")
    assert times == [0, 600, 1200, 1800, 2400]
    assert limit_at - T0 == 2400


def _landed_wait_flow():
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    wait = dict(_find_id(doc["procedures"], "landed-wait"))
    wait.pop("on", None)
    flow = {"cflow": 2, "name": "landed-wait-flow", "nodes": {"a": {"prompt": "A"}},
            "body": {"seq": [wait, "a"]}}
    return wait, frontend.compile_text(json.dumps(flow, ensure_ascii=False))


def test_landed_wait_polls_291_times_in_the_24_hour_wait(tmp_path):
    wait, chart = _landed_wait_flow()
    assert wait["wait"]["poll"] == {"seconds": 60, "strategy": "fibonacci", "max": 300}
    assert wait["wait"]["seconds"] == 86400
    kw = {"cwd": str(tmp_path), "scope": "l"}
    runtime.start(chart, caps={}, now=T0, **kw)
    calls = []

    def runner(probe, cwd):
        calls.append(now)
        return (1, "not yet: origin/master does not contain merge abc")
    now = T0
    while True:
        st = runtime.wait_tick(now, runner, **kw)
        if not st.get("waits"):
            break
        due = st["waits"][0]["due"]
        now = min(calls[-1] + st["waits"][0]["poll_now"], due)
    assert len(calls) == 291            # uniform 60 s: 1440
    assert max(b - a for a, b in zip(calls, calls[1:])) == 300   # was 60


def test_landed_wait_still_gives_up_after_three_unclear_answers_in_two_minutes(tmp_path):
    _wait, chart = _landed_wait_flow()
    kw = {"cwd": str(tmp_path), "scope": "u"}
    runtime.start(chart, caps={}, now=T0, **kw)
    calls = []

    def runner(probe, cwd):
        calls.append(now - T0)
        return (2, "cannot tell: no commit of its own")
    now = T0
    for _ in range(10):
        st = runtime.wait_tick(now, runner, **kw)
        if not st.get("waits"):
            break
        now = T0 + calls[-1] + st["waits"][0]["poll_now"]
    assert calls == [0, 60, 120]


def test_the_timer_bar_spans_the_paced_interval():
    """The rail's countdown starts at opens - interval; a paced option's
    window is its current step's interval (interval_now), not the base."""
    from claude_launcher.daemon import cflow2_web

    choice = {"instance": "r/await@9", "node": "r/await", "label": "await-landing",
              "options": [{"name": "nudge", "interval": 600, "interval_now": 1200,
                           "pace": {"strategy": "fibonacci", "max": 1800},
                           "window_opens_at": "1970-01-01T00:33:20Z"}]}
    got = {t["kind"]: t for t in cflow2_web.run_timers({"choices": [choice]}, "s1")}
    assert got["window"]["since"] == 2000.0 - 1200
    assert "interval 1200s" in got["window"]["detail"]
    choice["held"] = {"option": "nudge", "reason": "r", "since": 900.0,
                      "opens_at": "1970-01-01T00:33:20Z"}
    got = {t["kind"]: t for t in cflow2_web.run_timers({"choices": [choice]}, "s1")}
    assert got["hold"]["since"] == 2000.0 - 1200
    # a uniform option has no interval_now and keeps the base
    del choice["held"], choice["options"][0]["interval_now"]
    got = {t["kind"]: t for t in cflow2_web.run_timers({"choices": [choice]}, "s1")}
    assert got["window"]["since"] == 2000.0 - 600
