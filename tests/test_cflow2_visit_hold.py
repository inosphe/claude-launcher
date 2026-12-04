"""loop.visit_hold (claunch-fb1ej): how the run's visit limit is answered when
it parks a loop's body -- declared raises, a release that writes a bool start
input false and ends the loop normally, and a timeout that applies the
release by itself."""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import check, executors, frontend, runtime
from claude_launcher.daemon import cflow2_approve, flow_nudge


T0 = 1_000_000.0
SCOPE = "w1"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    executors.register(None)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    monkeypatch.setattr(runtime, "WITHDRAW_FN", lambda item, sender: None)
    yield
    runtime.verify_join(30)
    executors.register(None)


SRC = """
    max_visits: 2
    inputs:
      on: {type: bool, default: true, set_by: [user]}
    nodes:
      a: {prompt: A}
      after: {prompt: AFTER}
    body:
      seq:
        - loop:
            while: "$data.inputs.on == true"
            max: 1000
            visit_hold: {extend: [100, 50, 200], timeout: 300, release: on}
            do: a
        - after
"""


def _compile(src):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


class Drv:
    def __init__(self, tmp_path, src=SRC, now=T0):
        self.cwd = str(tmp_path)
        self.now = now
        self.st = runtime.start(_compile(src), cwd=self.cwd, scope=SCOPE, caps={}, now=now)

    def kw(self, **over):
        out = {"cwd": self.cwd, "scope": SCOPE, "now": self.now}
        out.update(over)
        return out

    def tasks(self):
        return sorted(t["label"] for t in self.st.get("tasks", []))

    def inst(self, label):
        (iid,) = [t["instance"] for t in self.st["tasks"] if t["label"] == label]
        return iid

    def report(self, label):
        self.st = runtime.report(self.inst(label), "ok", None, **self.kw())
        return self.st

    def to_limit(self):
        self.report("a")
        self.report("a")
        assert self.st["reason"] == "visit_limit", self.st.get("reason")
        return self.st["visit_limits"][0]


def test_the_hold_carries_the_loops_policy_and_deadline(tmp_path):
    d = Drv(tmp_path)
    lim = d.to_limit()
    hold = lim["visit_hold"]
    assert hold["extend"] == [50, 100, 200]
    assert hold["release"] == "on" and hold["timeout"] == 300
    assert hold["deadline"] == pytest.approx(T0 + 300)


@pytest.mark.parametrize("by", [50, 100, 200])
def test_each_declared_raise_opens_that_many_visits(tmp_path, by):
    d = Drv(tmp_path)
    d.to_limit()
    d.st = runtime.extend_visits(by=by, **d.kw())
    assert d.st["status"] == "running" and d.tasks() == ["a"]
    assert runtime.status(**d.kw())["data"]["inputs"]["on"] is True
    for _ in range(by):
        d.report("a")
    assert d.st["reason"] == "visit_limit"
    assert d.st["visit_limits"][0]["max"] == 2 + by


def test_release_turns_the_input_off_and_ends_the_loop_normally(tmp_path):
    d = Drv(tmp_path)
    d.to_limit()
    d.st = runtime.extend_visits(release=True, **d.kw())
    assert d.st["status"] == "running"
    assert d.tasks() == ["after"]
    assert d.st["data"]["inputs"]["on"] is False
    sets = [e for e in runtime.journal(cwd=d.cwd, scope=SCOPE) if e["event"] == "input_set"]
    assert sets[-1]["name"] == "on" and sets[-1]["value"] is False
    assert sets[-1]["by"] == "user" and sets[-1]["was"] is True
    assert not d.st.get("visit_limits")


REENTRY = """
    max_visits: 2
    inputs:
      on: {type: bool, default: true, set_by: [user]}
    nodes:
      a: {prompt: A}
      b: {prompt: B}
      after: {prompt: AFTER}
    body:
      loop:
        while: "true"
        max: 1000
        do:
          seq:
            - loop:
                while: "$data.inputs.on == true"
                max: 1000
                visit_hold: {extend: [50], timeout: 300, release: on}
                do: {seq: [a, b]}
            - after
"""


def test_a_release_gives_the_body_a_fresh_budget_for_the_next_turn_on(tmp_path):
    # the outer loop enters the held loop again once its input is back on:
    # the body (and the nodes under it) must run, not park on the limit the
    # first pass already used up (review of claunch-fb1ej)
    d = Drv(tmp_path, REENTRY)
    for _ in range(2):
        d.report("a")
        d.report("b")
    assert d.st["reason"] == "visit_limit", d.st.get("reason")
    d.st = runtime.extend_visits(release=True, **d.kw())
    assert d.tasks() == ["after"]
    runtime.set_input("on", True, caller=runtime.CALLER_USER, **d.kw())
    d.report("after")
    assert d.st["status"] == "running" and d.tasks() == ["a"], d.st.get("reason")
    for _ in range(2):
        d.report("a")
        d.report("b")
    # a fresh budget is max_visits again, and then the hold comes back
    assert d.st["reason"] == "visit_limit"
    lim = runtime.status(**d.kw())["visit_limits"][0]
    assert lim["visits"] == 6 and lim["max"] == 5


def test_no_answer_within_the_timeout_releases_by_itself(tmp_path):
    d = Drv(tmp_path)
    d.to_limit()
    early = runtime.wait_tick(T0 + 299, cwd=d.cwd, scope=SCOPE)
    assert early["reason"] == "visit_limit" and not early["ticked"]
    late = runtime.wait_tick(T0 + 300, cwd=d.cwd, scope=SCOPE)
    assert late["ticked"]
    assert sorted(t["label"] for t in late["tasks"]) == ["after"]
    assert late["data"]["inputs"]["on"] is False
    sel = [e for e in runtime.journal(cwd=d.cwd, scope=SCOPE) if e["event"] == "selected"]
    assert sel[-1]["option"] == "release" and sel[-1]["by"] == "timeout"


def test_an_answer_before_the_deadline_cancels_the_timeout(tmp_path):
    d = Drv(tmp_path)
    d.to_limit()
    d.st = runtime.extend_visits(by=50, **d.kw())
    after = runtime.wait_tick(T0 + 1000, cwd=d.cwd, scope=SCOPE)
    assert not after["ticked"] and sorted(t["label"] for t in after["tasks"]) == ["a"]
    assert after["data"]["inputs"]["on"] is True


def test_the_dashboard_and_api_route_release(tmp_path):
    import time

    # cflow2_approve answers at the wall clock: start there, or the hold's
    # deadline (T0 + 300) has long passed and the tick releases it first
    d = Drv(tmp_path, now=time.time())
    d.to_limit()
    st = cflow2_approve.extend(d.cwd, SCOPE, {"kind": "visits", "release": True})
    assert sorted(t["label"] for t in st["tasks"]) == ["after"]


def test_a_hold_without_policy_keeps_the_plain_answers(tmp_path):
    d = Drv(tmp_path, """
        max_visits: 2
        nodes:
          a: {prompt: A}
        body:
          loop: {while: "true", max: 10, do: a}
    """)
    lim = d.to_limit()
    assert "visit_hold" not in lim
    with pytest.raises(runtime.FlowError, match="declares no release"):
        runtime.extend_visits(release=True, **d.kw())
    assert runtime.wait_tick(T0 + 10_000, cwd=d.cwd, scope=SCOPE)["reason"] == "visit_limit"
    with pytest.raises(runtime.FlowError, match="two answers"):
        runtime.extend_visits(stop=True, release=True, **d.kw())


def test_the_notification_presses_follow_the_policy():
    hold = {"extend": [50, 100, 200], "release": "emergency_merge", "timeout": 300}
    presses = flow_nudge.visit_hold_presses(hold)
    bodies = [extra for _label, extra in presses]
    assert bodies == [{"by": 50, "visits": True}, {"by": 100, "visits": True},
                      {"by": 200, "visits": True}, {"release": True, "visits": True},
                      {"stop": True, "visits": True}]
    entry = {"cwd": "/x", "scope": "s"}
    answer = {"kind": "visit_limit", "instance": "i@1", "visit_hold": hold}
    got = flow_nudge.v2_presses(entry, answer)
    assert [p["body"].get("by") for p in got][:3] == [50, 100, 200]
    plain = flow_nudge.v2_presses(entry, {"kind": "visit_limit", "instance": "i@1"})
    assert [p["label"] for p in plain] == ["Allow one more visit", "Stop here"]


@pytest.mark.parametrize("hold, msg", [
    ("{timeout: 300}", "needs release"),
    ("{extend: [0]}", "at least 1"),
    ("{extend: []}", "1 to 6"),
    ("{}", "needs extend or release"),
    ("{extend: [5], bogus: 1}", "bogus"),
])
def test_a_bad_visit_hold_is_refused_at_compile(hold, msg):
    with pytest.raises(frontend.FrontendError, match=msg):
        _compile(f"""
            nodes:
              a: {{prompt: A}}
            body:
              loop: {{while: "true", max: 3, visit_hold: {hold}, do: a}}
        """)


def test_release_must_name_a_declared_bool_input():
    chart = _compile("""
        inputs:
          name: {type: string, default: ""}
        nodes:
          a: {prompt: A}
        body:
          loop: {while: "true", max: 3, visit_hold: {release: name}, do: a}
    """)
    codes = [f.code for f in check.errors(chart)]
    assert "visit-hold-release" in codes


def test_the_leader_emergency_loop_declares_the_policy():
    from pathlib import Path

    import claude_launcher

    path = (Path(claude_launcher.__file__).parent / "workflows" / "v2"
            / "improv-leader-v2.yaml")
    chart = frontend.compile_text(path.read_text(encoding="utf-8"), source=str(path))
    (loop,) = [n for n in chart.walk() if n.label == "emergency-loop" or n.id.endswith("emergency-loop")]
    assert loop.get("visit_hold") == {"extend": [50, 100, 200], "timeout": 300.0,
                                      "release": "emergency_merge"}
    assert "visit-hold-release" not in [f.code for f in check.errors(chart)]
