"""loop.limit_hold (claunch-1ltj1; formerly loop.visit_hold, claunch-fb1ej):
how a loop's ``loop_limit`` card is answered -- declared raises in place of
the ones sized from ``max``, a release that writes a bool start input false
and ends the loop normally, and a timeout that applies the release by
itself. ``visit_hold`` is still read, the same, and ``cflow2 check`` warns
on it."""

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
    inputs:
      on: {type: bool, default: true, set_by: [user]}
    nodes:
      a: {prompt: A}
      after: {prompt: AFTER}
    body:
      seq:
        - loop:
            while: "$data.inputs.on == true"
            max: 2
            limit_hold: {extend: [100, 50, 200], timeout: 300, release: on}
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
        assert self.st["reason"] == "loop_limit", self.st.get("reason")
        return self.st["loop_limits"][0]


def test_the_card_carries_the_loops_policy_and_deadline(tmp_path):
    d = Drv(tmp_path)
    lim = d.to_limit()
    hold = lim["limit_hold"]
    assert hold["extend"] == [50, 100, 200]
    assert hold["release"] == "on" and hold["timeout"] == 300
    assert hold["deadline"] == pytest.approx(T0 + 300)


@pytest.mark.parametrize("by", [50, 100, 200])
def test_each_declared_raise_opens_that_many_iterations(tmp_path, by):
    d = Drv(tmp_path)
    d.to_limit()
    d.st = runtime.extend_loop(by=by, **d.kw())
    assert d.st["status"] == "running" and d.tasks() == ["a"]
    for _ in range(by):
        d.report("a")
    assert d.st["reason"] == "loop_limit"
    assert d.st["loop_limits"][0]["max"] == 2 + by


def test_release_turns_the_input_off_and_ends_the_loop_normally(tmp_path):
    d = Drv(tmp_path)
    d.to_limit()
    d.st = runtime.extend_loop(release=True, **d.kw())
    assert d.st["status"] == "running"
    assert d.tasks() == ["after"]
    assert d.st["data"]["inputs"]["on"] is False
    events = runtime.journal(cwd=d.cwd, scope=SCOPE)
    sets = [e for e in events if e["event"] == "input_set"]
    assert sets[-1]["name"] == "on" and sets[-1]["value"] is False
    assert sets[-1]["by"] == "user" and sets[-1]["was"] is True
    sel = [e for e in events if e["event"] == "selected"]
    assert sel[-1]["option"] == "release" and sel[-1]["kind"] == "loop_limit"
    assert not d.st.get("loop_limits")


def test_no_answer_within_the_timeout_releases_by_itself(tmp_path):
    d = Drv(tmp_path)
    d.to_limit()
    early = runtime.wait_tick(T0 + 299, cwd=d.cwd, scope=SCOPE)
    assert early["reason"] == "loop_limit" and not early["ticked"]
    late = runtime.wait_tick(T0 + 300, cwd=d.cwd, scope=SCOPE)
    assert late["ticked"]
    assert sorted(t["label"] for t in late["tasks"]) == ["after"]
    assert late["data"]["inputs"]["on"] is False
    sel = [e for e in runtime.journal(cwd=d.cwd, scope=SCOPE) if e["event"] == "selected"]
    assert sel[-1]["option"] == "release" and sel[-1]["by"] == "timeout"
    assert sel[-1]["kind"] == "loop_limit"


def test_an_answer_before_the_deadline_cancels_the_timeout(tmp_path):
    d = Drv(tmp_path)
    d.to_limit()
    d.st = runtime.extend_loop(by=50, **d.kw())
    after = runtime.wait_tick(T0 + 1000, cwd=d.cwd, scope=SCOPE)
    assert not after["ticked"] and sorted(t["label"] for t in after["tasks"]) == ["a"]
    assert after["data"]["inputs"]["on"] is True


def test_raises_without_a_release_run_no_timer(tmp_path):
    d = Drv(tmp_path, SRC.replace("{extend: [100, 50, 200], timeout: 300, release: on}",
                                  "{extend: [100, 500, 1000]}"))
    lim = d.to_limit()
    assert lim["limit_hold"]["extend"] == [100, 500, 1000]
    assert "deadline" not in lim["limit_hold"]
    with pytest.raises(runtime.FlowError, match="declares no release"):
        runtime.extend_loop(release=True, **d.kw())
    assert runtime.wait_tick(T0 + 10_000, cwd=d.cwd, scope=SCOPE)["reason"] == "loop_limit"


def test_the_dashboard_and_api_route_release(tmp_path):
    import time

    # cflow2_approve answers at the wall clock: start there, or the hold's
    # deadline (T0 + 300) has long passed and the tick releases it first
    d = Drv(tmp_path, now=time.time())
    d.to_limit()
    st = cflow2_approve.extend(d.cwd, SCOPE, {"kind": "loop", "release": True})
    assert sorted(t["label"] for t in st["tasks"]) == ["after"]


def test_a_loop_without_policy_keeps_the_plain_answers(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          a: {prompt: A}
        body:
          loop: {while: "true", max: 2, do: a}
    """)
    lim = d.to_limit()
    assert "limit_hold" not in lim
    with pytest.raises(runtime.FlowError, match="declares no release"):
        runtime.extend_loop(release=True, **d.kw())
    with pytest.raises(runtime.FlowError, match="separate answers"):
        runtime.extend_loop(stop=True, release=True, **d.kw())


def test_the_notification_presses_follow_the_policy():
    hold = {"extend": [100, 500, 1000], "release": "emergency_merge", "timeout": 300}
    presses = flow_nudge.limit_hold_presses(hold, 500)
    bodies = [extra for _label, extra in presses]
    assert bodies == [{"by": 100}, {"by": 500}, {"by": 1000}, {"release": True},
                      {"stop": True}]
    entry = {"cwd": "/x", "scope": "s"}
    answer = {"kind": "loop_limit", "instance": "i@1", "max": 500, "limit_hold": hold}
    got = flow_nudge.v2_presses(entry, answer)
    assert [p["body"].get("by") for p in got][:3] == [100, 500, 1000]
    # a loop without limit_hold keeps the raises sized from its max
    plain = flow_nudge.v2_presses(entry, {"kind": "loop_limit", "instance": "i@1", "max": 5})
    assert [p["body"].get("by") for p in plain][:2] == [1, 3]
    # release-only: the raises fall back to the ones sized from max
    rel = flow_nudge.limit_hold_presses({"release": "on"}, 25)
    assert [extra for _l, extra in rel] == [{"by": 5}, {"by": 15}, {"release": True},
                                            {"stop": True}]


def test_the_visit_hold_presses_are_unchanged():
    hold = {"extend": [50, 100, 200], "release": "emergency_merge", "timeout": 300}
    bodies = [extra for _label, extra in flow_nudge.visit_hold_presses(hold)]
    assert bodies == [{"by": 50, "visits": True}, {"by": 100, "visits": True},
                      {"by": 200, "visits": True}, {"release": True, "visits": True},
                      {"stop": True, "visits": True}]


@pytest.mark.parametrize("key", ["limit_hold", "visit_hold"])
@pytest.mark.parametrize("hold, msg", [
    ("{timeout: 300}", "needs release"),
    ("{extend: [0]}", "at least 1"),
    ("{extend: []}", "1 to 6"),
    ("{}", "needs extend or release"),
    ("{extend: [5], bogus: 1}", "bogus"),
])
def test_a_bad_hold_is_refused_at_compile(key, hold, msg):
    with pytest.raises(frontend.FrontendError, match=msg):
        _compile(f"""
            nodes:
              a: {{prompt: A}}
            body:
              loop: {{while: "true", max: 3, {key}: {hold}, do: a}}
        """)


def test_both_names_at_once_are_refused():
    with pytest.raises(frontend.FrontendError, match="one key"):
        _compile("""
            nodes:
              a: {prompt: A}
            body:
              loop: {while: "true", max: 3, limit_hold: {extend: [1]},
                     visit_hold: {extend: [1]}, do: a}
        """)


def test_visit_hold_is_read_as_limit_hold_and_check_warns(tmp_path):
    src = SRC.replace("limit_hold:", "visit_hold:")
    chart = _compile(src)
    (loop,) = [n for n in chart.walk() if n.type == "loop"]
    assert loop.get("limit_hold") == {"extend": [50, 100, 200], "timeout": 300.0,
                                      "release": "on"}
    warns = [f for f in check.check(chart) if f.code == "visit-hold-alias"]
    assert len(warns) == 1 and "limit_hold" in warns[0].message
    assert not check.errors(chart)
    # and it answers the loop limit the same way
    d = Drv(tmp_path, src)
    assert d.to_limit()["limit_hold"]["release"] == "on"
    clean = _compile(SRC)
    assert "visit-hold-alias" not in [f.code for f in check.check(clean)]


def test_a_snapshot_compiled_with_the_former_key_is_still_read(tmp_path):
    # a running run carries the chart it started with: one compiled before
    # the rename holds the policy under ``visit_hold``
    chart = _compile(SRC)
    (loop,) = [n for n in chart.walk() if n.type == "loop"]
    loop.props["visit_hold"] = loop.props.pop("limit_hold")
    d = Drv.__new__(Drv)
    d.cwd, d.now = str(tmp_path), T0
    d.st = runtime.start(chart, cwd=d.cwd, scope=SCOPE, caps={}, now=T0)
    assert d.to_limit()["limit_hold"]["extend"] == [50, 100, 200]


@pytest.mark.parametrize("key", ["limit_hold", "visit_hold"])
def test_release_must_name_a_declared_bool_input(key):
    chart = _compile(f"""
        inputs:
          name: {{type: string, default: ""}}
        nodes:
          a: {{prompt: A}}
        body:
          loop: {{while: "true", max: 3, {key}: {{release: name}}, do: a}}
    """)
    errs = [f for f in check.errors(chart) if f.code == "visit-hold-release"]
    assert errs and f"{key}.release" in errs[0].message


def _bundled(name):
    from pathlib import Path

    import claude_launcher

    path = Path(claude_launcher.__file__).parent / "workflows" / "v2" / name
    return frontend.compile_text(path.read_text(encoding="utf-8"), source=str(path))


def _loop(chart, name):
    (loop,) = [n for n in chart.walk()
               if n.type == "loop" and (n.label == name or n.id.endswith(name))]
    return loop


def test_the_leader_emergency_loop_declares_the_policy():
    chart = _bundled("improv-leader-v2.yaml")
    loop = _loop(chart, "emergency-loop")
    assert loop.get("limit_hold") == {"extend": [50, 100, 200], "timeout": 300.0,
                                      "release": "emergency_merge"}
    codes = [f.code for f in check.check(chart)]
    assert "visit-hold-release" not in codes and "visit-hold-alias" not in codes


@pytest.mark.parametrize("workflow, loops", [
    ("improv-coordinator-v2.yaml", ["issue-loop", "intake-loop"]),
    ("milestone-scheduler-v2.yaml", ["schedule", "landing"]),
])
def test_the_long_loops_ask_in_hundreds(workflow, loops):
    # claunch-1ltj1: these loops run for days; a card sized from max (1/5 and
    # 3/5) would offer 100/300 on a 500-max loop and 1000/3000 on 5000
    chart = _bundled(workflow)
    for name in loops:
        assert _loop(chart, name).get("limit_hold") == {
            "extend": [100, 500, 1000], "timeout": None, "release": None}, name
