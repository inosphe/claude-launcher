"""cflow v2 runtime: advance semantics of every combinator (docs/cflow-v2.md 4)."""

from __future__ import annotations

import json
import textwrap

import pytest

from claude_launcher.cflow2 import executors, frontend, ir, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    # the run's driver defaults to $CLAUNCH_SESSION; tests are unmanaged
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


class Drv:
    """A driver over one run in a tmp cwd."""

    def __init__(self, tmp_path, src, caps=None, params=None, scope="t"):
        self.cwd = str(tmp_path)
        self.scope = scope
        if src.startswith(TASKS):
            src = TASKS + textwrap.dedent(src[len(TASKS):])
        chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
        self.st = runtime.start(chart, cwd=self.cwd, scope=scope, params=params,
                                caps=caps if caps is not None else {}, now=T0)

    def kw(self, now=None):
        return {"cwd": self.cwd, "scope": self.scope, "now": now if now is not None else T0}

    def status(self, now=None):
        self.st = runtime.status(**self.kw(now))
        return self.st

    def tasks(self):
        return [t["label"] for t in self.st.get("tasks", [])]

    def inst(self, label):
        hits = [t["instance"] for t in self.st["tasks"] if t["label"] == label]
        assert len(hits) == 1, (label, self.st.get("tasks"))
        return hits[0]

    def report(self, ref, outcome="ok", value=None, now=None):
        self.st = runtime.report(ref, outcome, value, **self.kw(now))
        return self.st

    def do(self, *labels, outcome="ok"):
        for label in labels:
            self.report(self.inst(label), outcome)
        return self.st

    def select(self, option, node=None, reason=None, caller="agent"):
        self.st = runtime.select(node, option, reason, caller=caller, **self.kw())
        return self.st

    def tick(self, now, probe=None):
        self.st = runtime.wait_tick(now, probe, cwd=self.cwd, scope=self.scope)
        return self.st

    def journal(self):
        return runtime.journal(cwd=self.cwd, scope=self.scope)

    def events(self, name):
        return [e for e in self.journal() if e["event"] == name]

    def state(self):
        return RunStore(self.cwd, self.scope).load_state()


TASKS = """
nodes:
  a: {prompt: A}
  b: {prompt: B}
  c: {prompt: C}
  d: {prompt: D}
  f: {prompt: F, returns: {ok: {}, fail: {}, rework: {}}}
"""


def test_seq_runs_in_order_and_finishes(tmp_path):
    d = Drv(tmp_path, TASKS + "body: {seq: [a, b, c]}\n")
    assert d.tasks() == ["a"]
    d.do("a")
    assert d.tasks() == ["b"]
    d.do("b", "c")
    assert d.st["status"] == "done" and d.st["outcome"] == "ok"
    st = d.state()
    assert st["visits"]["a"] == 1 and st["inst"] == {}
    assert [e["event"] for e in d.journal()][0] == "started"
    assert d.journal()[-1]["event"] == "done"


def test_waterfall_passes_prev_and_renders_params(tmp_path):
    d = Drv(tmp_path, """
        params:
          who: {default: bob}
        nodes:
          a: {prompt: "A for ${params.who}", returns: {ok: {n: int}}}
          b: {prompt: "B got ${prev.n} ${data.missing}"}
        body: {waterfall: [a, b]}
    """)
    assert d.st["tasks"][0]["prompt"] == "A for bob"
    d.report("a", "ok", {"n": 7})
    assert d.st["tasks"][0]["prompt"] == "B got 7 ${data.missing}"


def test_non_ok_outcome_stops_seq_and_fails_run(tmp_path):
    d = Drv(tmp_path, TASKS + "body: {seq: [f, b]}\n")
    d.report("f", "rework")
    assert d.st["status"] == "failed" and d.st["outcome"] == "rework"


def test_report_validation(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          a: {prompt: A, returns: {ok: {n: int, note: "str?"}, blocked: {why: str}}}
        body: a
    """)
    with pytest.raises(runtime.FlowError, match="unknown outcome"):
        d.report("a", "weird")
    with pytest.raises(runtime.FlowError, match="must be int"):
        d.report("a", "ok", {"n": "x"})
    with pytest.raises(runtime.FlowError, match="missing field 'why'"):
        d.report("a", "blocked", {})
    d.report("a", "ok", {"n": 1})  # optional note missing is fine
    assert d.st["status"] == "done"


def test_fail_is_always_accepted(tmp_path):
    d = Drv(tmp_path, TASKS + "body: a\n")
    d.report("a", "fail", {"reason": "x"})
    assert d.st["status"] == "failed"


def test_cond_first_true_guard_and_else(tmp_path):
    src = TASKS + """
        data: {n: 2}
        body:
          cond:
            - {if: "$data.n > 5", then: a}
            - {if: "$data.n > 1", then: b}
            - {else: c}
    """
    d = Drv(tmp_path, src)
    assert d.tasks() == ["b"]


def test_cond_without_match_fails(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          cond:
            - {if: "false", then: a}
    """)
    assert d.st["status"] == "failed"
    assert "no cond branch" in d.st["value"]["reason"]


def test_choose_guards_reason_and_chooser(tmp_path):
    d = Drv(tmp_path, TASKS + """
        data: {ready: false}
        body:
          choose:
            prompt: pick
            require_reason: true
            options:
              go: {description: go on, when: "$data.ready", then: a}
              wait: {then: b}
    """)
    ch = d.st["choices"][0]
    assert [o["name"] for o in ch["options"]] == ["wait"]
    assert ch["unavailable"][0]["name"] == "go"
    with pytest.raises(runtime.FlowError, match="not available"):
        d.select("go", reason="r")
    with pytest.raises(runtime.FlowError, match="requires a reason"):
        d.select("wait")
    d.select("wait", reason="because")
    assert d.tasks() == ["b"]


def test_a_person_may_pick_without_a_reason(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          choose:
            chooser: user
            prompt: pick
            require_reason: true
            options:
              wait: {then: b}
    """)
    d.select("wait", caller="user")
    assert d.tasks() == ["b"]
    assert d.events("selected")[0]["option"] == "wait"


def test_user_chooser_refuses_agent(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          choose:
            chooser: user
            options:
              x: {then: a}
    """)
    with pytest.raises(runtime.FlowError, match="user"):
        d.select("x")
    d.select("x", caller="user")
    assert d.tasks() == ["a"]


def test_bind_and_while_loop_with_limit_and_extend(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          step: {prompt: "iter", returns: {ok: {more: bool}}}
        body:
          loop:
            while: "$data.r == null or $data.r.more"
            max: 2
            do: {seq: [step], bind: r}
    """)
    d.report("step", "ok", {"more": True})
    d.report("step", "ok", {"more": True})
    assert d.st["status"] == "waiting_approval" and d.st["reason"] == "loop_limit"
    assert d.st["loop_limits"][0]["iterations"] == 2
    d.st = runtime.extend_loop(None, 1, **d.kw())
    assert d.st["status"] == "running" and d.tasks() == ["step"]
    d.report("step", "ok", {"more": False})
    assert d.st["status"] == "done"
    assert d.state()["visits"]["step"] == 3
    assert d.state()["data"]["r"] == {"more": False}


def test_loop_limit_stop(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          loop: {while: "true", max: 1, do: a}
    """)
    d.do("a")
    d.st = runtime.extend_loop(None, stop=True, **d.kw())
    assert d.st["status"] == "failed"


def test_loop_limit_reset_counts_from_zero_with_the_declared_max(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          step: {prompt: "iter", returns: {ok: {more: bool}}}
        body:
          loop:
            while: "$data.r == null or $data.r.more"
            max: 2
            do: {seq: [step], bind: r}
    """)
    d.report("step", "ok", {"more": True})
    d.report("step", "ok", {"more": True})
    d.st = runtime.extend_loop(None, 1, **d.kw())
    d.report("step", "ok", {"more": True})
    lim = d.st["loop_limits"][0]
    assert (lim["iterations"], lim["max"]) == (3, 3)
    d.st = runtime.extend_loop(None, reset=True, **d.kw())
    assert d.st["status"] == "running" and d.tasks() == ["step"]
    assert d.events("selected")[-1]["option"] == "reset"
    assert d.events("selected")[-1]["count"] == 3
    d.report("step", "ok", {"more": True})
    assert d.st["status"] == "running"
    d.report("step", "ok", {"more": True})
    # the earlier +1 is dropped: two more iterations, then the limit again
    lim = d.st["loop_limits"][0]
    assert d.st["reason"] == "loop_limit" and (lim["iterations"], lim["max"]) == (2, 2)
    assert d.state()["approvals"][0]["iterations"] == 2
    assert d.state()["visits"]["step"] == 5


def test_loop_limit_reset_keeps_the_foreach_place(tmp_path):
    d = Drv(tmp_path, """
        data: {xs: [one, two, three]}
        nodes:
          s: {prompt: "do ${item}", returns: {ok: {n: str}}}
        body:
          foreach: {in: "$data.xs", max: 1, do: s}
    """)
    d.report("s", "ok", {"n": "one"})
    assert d.st["reason"] == "loop_limit"
    d.st = runtime.extend_loop(None, reset=True, **d.kw())
    assert d.st["tasks"][0]["prompt"] == "do two"
    d.report("s", "ok", {"n": "two"})
    d.st = runtime.extend_loop(None, reset=True, **d.kw())
    d.report("s", "ok", {"n": "three"})
    assert d.st["status"] == "done"
    assert d.st["value"] == [{"n": "one"}, {"n": "two"}, {"n": "three"}]


def test_loop_limit_reset_refusals(tmp_path):
    d = Drv(tmp_path, TASKS + """
        data: {xs: [1, 2, 3]}
        body:
          foreach: {in: "$data.xs", concurrent: true, max: 2, do: a}
    """)
    with pytest.raises(runtime.FlowError, match="no iterations to reset"):
        runtime.extend_loop(None, reset=True, **d.kw())
    with pytest.raises(runtime.FlowError, match="not both"):
        runtime.extend_loop(None, reset=True, stop=True, **d.kw())
    assert d.status()["status"] == "waiting_approval"


SELF_ANSWER = """
        nodes:
          s: {prompt: S, returns: {ok: {n: int}}}
        body:
          loop:
            while: "true"
            max: 1
            self_answer: {probe: "check-the-wait", describe: 착지했는가}
            do: s
"""


def _self_extend(d, runner, reason="상위가 머지 커밋 해시를 보냈다"):
    return runtime.self_extend_loop(None, reason=reason, runner=runner, **d.kw())


def test_a_declared_check_opens_the_loop_limit_for_the_driver(tmp_path):
    """claunch-9poqc: a loop at its max that declares ``self_answer`` can be
    opened by the run's driver, one iteration, once its check exits 0 -- the
    turn a merge notice wakes does not have to wait for a person."""
    seen = []

    def runner(probe, cwd, **kw):
        seen.append((probe, cwd))
        return (0, "landed")

    d = Drv(tmp_path, SELF_ANSWER)
    d.report("s", "ok", {"n": 1})
    assert d.st["reason"] == "loop_limit"
    lim = d.st["loop_limits"][0]
    assert lim["self_answer"] == {"describe": "착지했는가", "tool": "flow_extend"}
    assert d.state()["approvals"][0]["self_answer"]["describe"] == "착지했는가"
    assert d.events("waiting")[-1]["self_answer"] is True

    d.st = _self_extend(d, runner)
    assert seen == [("check-the-wait", d.cwd)]
    assert d.st["status"] == "running" and d.tasks() == ["s"]
    ev = d.events("selected")[-1]
    assert (ev["option"], ev["by"], ev["by_self"], ev["reason"]) == (
        "extend", 1, True, "상위가 머지 커밋 해시를 보냈다")
    assert d.state()["approvals"] == []
    # one iteration, not a blank cheque: the limit stands again after it
    d.report("s", "ok", {"n": 2})
    assert d.st["reason"] == "loop_limit"


def test_a_failing_check_leaves_the_limit_to_a_person(tmp_path):
    def runner(probe, cwd, **kw):
        return (1, "not merged yet")

    d = Drv(tmp_path, SELF_ANSWER)
    d.report("s", "ok", {"n": 1})
    with pytest.raises(runtime.FlowError, match="did not pass"):
        _self_extend(d, runner)
    d.status()
    assert d.st["status"] == "waiting_approval" and d.st["reason"] == "loop_limit"
    assert len(d.st["loop_limits"]) == 1
    assert d.state()["approvals"], "the person's card is still standing"
    assert not d.events("selected")


def test_a_loop_without_the_check_is_a_persons_limit(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          loop: {while: "true", max: 1, do: a}
    """)
    d.do("a")
    with pytest.raises(runtime.FlowError, match="declares no self_answer"):
        _self_extend(d, lambda probe, cwd, **kw: (0, "would have passed"))
    assert d.status()["reason"] == "loop_limit"


def test_a_self_answered_limit_still_needs_a_reason(tmp_path):
    d = Drv(tmp_path, SELF_ANSWER)
    d.report("s", "ok", {"n": 1})
    with pytest.raises(runtime.FlowError, match="say why"):
        _self_extend(d, lambda probe, cwd, **kw: (0, "landed"), reason="  ")
    assert d.status()["reason"] == "loop_limit"


def test_until_runs_body_first(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          s: {prompt: S, returns: {ok: {n: int}}}
        body:
          loop:
            until: "$data.v.n >= 2"
            max: 5
            do: {seq: [s], bind: v}
    """)
    d.report("s", "ok", {"n": 1})
    d.report("s", "ok", {"n": 2})
    assert d.st["status"] == "done"


def test_foreach_sequential_items(tmp_path):
    d = Drv(tmp_path, """
        data: {xs: [one, two]}
        nodes:
          s: {prompt: "do ${item} / ${x}"}
        body:
          foreach: {in: "$data.xs", as: x, do: s}
    """)
    assert d.st["tasks"][0]["prompt"] == "do one / one"
    d.do("s")
    assert d.st["tasks"][0]["prompt"] == "do two / two"
    d.do("s")
    assert d.st["status"] == "done" and d.st["value"] == [None, None]


def test_foreach_parallel_instances(tmp_path):
    d = Drv(tmp_path, """
        data: {xs: [1, 2, 3]}
        nodes:
          s: {prompt: "n=${item}", returns: {ok: {sq: int}}}
        body:
          foreach: {in: "$data.xs", concurrent: true, do: s}
    """)
    ts = d.st["tasks"]
    assert len(ts) == 3 and len({t["instance"] for t in ts}) == 3
    assert [t["prompt"] for t in ts] == ["n=1", "n=2", "n=3"]
    with pytest.raises(runtime.FlowError, match="several"):
        d.report("s", "ok", {"sq": 1})
    for t in reversed(ts):
        d.report(t["instance"], "ok", {"sq": t["item"] ** 2})
    assert d.st["status"] == "done"
    assert d.st["value"] == [{"sq": 1}, {"sq": 4}, {"sq": 9}]


def test_foreach_parallel_over_max_waits_for_approval(tmp_path):
    d = Drv(tmp_path, TASKS + """
        data: {xs: [1, 2, 3]}
        body:
          foreach: {in: "$data.xs", concurrent: true, max: 2, do: a}
    """)
    assert d.st["status"] == "waiting_approval"
    d.st = runtime.extend_loop(None, 1, **d.kw())
    assert len(d.st["tasks"]) == 3


def test_retry_between_and_exhaustion(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          retry: {do: f, max: 2, between: b}
    """)
    d.report("f", "fail")
    assert d.tasks() == ["b"]
    d.do("b")
    assert d.tasks() == ["f"]
    d.report("f", "rework")
    assert d.st["status"] == "failed" and d.st["outcome"] == "rework"


def test_retry_until_and_every_pause(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          probe: {prompt: P, returns: {ok: {green: bool}}}
        body:
          retry:
            do: {seq: [probe], bind: p}
            max: 3
            every: 60
            until: "$data.p.green"
    """)
    d.report("probe", "ok", {"green": False})
    assert d.tasks() == [] and d.st["waits"][0]["kind"] == "pause"
    d.tick(T0 + 30)
    assert d.tasks() == []
    d.tick(T0 + 61)
    assert d.tasks() == ["probe"]
    d.report("probe", "ok", {"green": True}, now=T0 + 70)
    assert d.st["status"] == "done"


PAR = TASKS + """
body:
  concurrent:
    settle: {settle}
    branches:
      x: f
      y: b
      z: c
"""


def test_a_snapshot_with_the_old_par_type_is_read_as_concurrent(tmp_path):
    """claunch-u7zh7.2: a run snapshot saved before the rename holds type
    "par"; loading it keeps the branches, settle and runtime entry."""
    src = "cflow: 2\nname: t\n" + TASKS + textwrap.dedent(PAR[len(TASKS):])
    chart = frontend.compile_text(src.replace("{settle}", "all"))
    raw = chart.to_dict()
    raw["nodes"]["body"]["type"] = "par"
    loaded = ir.Chart.from_dict(raw)
    body = loaded.node("body")
    assert body.type == ir.T_CONCURRENT
    assert {"body", "f", "b", "c"} <= {n.id for n in loaded.walk("body")}
    st = runtime.start(loaded, cwd=str(tmp_path), scope="t", caps={}, now=T0)
    assert sorted(t["label"] for t in st["tasks"]) == ["b", "c", "f"]
    f_inst = next(t["instance"] for t in st["tasks"] if t["label"] == "f")
    st = runtime.report(f_inst, "ok", None, cwd=str(tmp_path), scope="t", now=T0)
    assert st["status"] == "running"
    assert sorted(t["label"] for t in st["tasks"]) == ["b", "c"]


def test_par_all_fails_fast_and_cancels(tmp_path):
    d = Drv(tmp_path, PAR.replace("{settle}", "all"))
    assert sorted(d.tasks()) == ["b", "c", "f"]
    d.report("f", "rework")
    assert d.st["status"] == "failed" and d.st["outcome"] == "rework"
    cancelled = [e for e in d.events("left") if e.get("outcome") == "cancelled"]
    assert {e["node"] for e in cancelled} == {"b", "c"}


def test_par_all_success_value(tmp_path):
    d = Drv(tmp_path, PAR.replace("{settle}", "all"))
    d.do("b", "c", "f")
    assert d.st["status"] == "done" and set(d.st["value"]) == {"x", "y", "z"}


def test_par_all_settled_waits_for_every_branch(tmp_path):
    d = Drv(tmp_path, PAR.replace("{settle}", "allSettled"))
    d.report("f", "fail")
    assert sorted(d.tasks()) == ["b", "c"]
    d.do("b", "c")
    assert d.st["status"] == "done"
    assert d.st["value"]["x"]["outcome"] == "fail"


def test_par_race_first_finisher_decides(tmp_path):
    d = Drv(tmp_path, PAR.replace("{settle}", "race"))
    d.do("c")
    assert d.st["status"] == "done"


def test_par_any(tmp_path):
    d = Drv(tmp_path, PAR.replace("{settle}", "any"))
    d.report("f", "fail")
    assert d.st["status"] == "running"
    d.do("b")
    assert d.st["status"] == "done"
    assert [e for e in d.events("left") if e.get("outcome") == "cancelled"][0]["node"] == "c"


def test_par_quorum(tmp_path):
    d = Drv(tmp_path, PAR.replace("{settle}", "quorum:2"))
    d.report("f", "fail")
    d.do("b")
    assert d.st["status"] == "running"
    d.do("c")
    assert d.st["status"] == "done"


def test_par_quorum_unreachable(tmp_path):
    d = Drv(tmp_path, PAR.replace("{settle}", "quorum:3"))
    d.report("f", "fail")
    assert d.st["status"] == "failed"


GATE = TASKS + """
body:
  concurrent:
    settle: {settle}
    branches:
      work: {loop: {while: "true", max: 2, do: a}}
      gate:
        id: door
        choose:
          chooser: user
          options:
            open: {then: b}
"""


def _optional_of(d):
    return {c["label"] or c["node"]: c["optional"] for c in d.st["choices"]}


def test_optional_choice_is_the_settle_of_the_region_around_it(tmp_path):
    """``optional`` on a choice (claunch-hbmhk): the region around it settles
    without its branch, so the run carries on and the engine cancels the
    door. Only the settle modes that decide on fewer than every branch can
    promise that, and a structure that does not prove it answers False -- a
    gate that really stops the run must never be drawn as a choice."""
    sub = tmp_path

    def opt(name, settle):
        (sub / name).mkdir()
        return _optional_of(Drv(sub / name, GATE.replace("{settle}", settle)))

    assert opt("race", "race") == {"door": True}
    assert opt("any", "any") == {"door": True}
    # Every branch of an ``all``/``allSettled`` region is required.
    assert opt("all", "all") == {"door": False}
    assert opt("settled", "allSettled") == {"door": False}
    # A quorum needs K branches, so the door is skippable while K is below
    # the number of branches.
    assert opt("q1", "quorum:1") == {"door": True}
    assert opt("q2", "quorum:2") == {"door": False}

    # One branch alone: race and any behave like all, and a choice outside
    # any par is the plain stop it always was.
    (sub / "solo").mkdir()
    assert _optional_of(Drv(sub / "solo", TASKS + """
        body:
          concurrent:
            settle: race
            branches:
              gate:
                id: door
                choose:
                  chooser: user
                  options: {open: {then: b}}
    """)) == {"door": False}
    (sub / "plain").mkdir()
    assert _optional_of(Drv(sub / "plain", TASKS + """
        body:
          choose:
            chooser: user
            options: {open: {then: b}}
    """)) == {"body": False}


def test_timeout_goes_to_else(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          timeout: {do: a, seconds: 100, else: b}
    """)
    d.tick(T0 + 50)
    assert d.tasks() == ["a"]
    d.tick(T0 + 101)
    assert d.tasks() == ["b"]
    d.do("b")
    assert d.st["status"] == "done"


def test_timeout_without_else_is_caught_by_try(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          try: {timeout: {do: a, seconds: 10}}
          catch: {timeout: b}
    """)
    d.tick(T0 + 11)
    assert d.tasks() == ["b"]


def test_try_catch_finally_order(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          try: {seq: [f, a]}
          catch: {rework: b}
          finally: c
    """)
    d.report("f", "rework")
    assert d.tasks() == ["b"]
    d.do("b")
    assert d.tasks() == ["c"]
    d.do("c")
    assert d.st["status"] == "done"
    order = [e["node"] for e in d.events("entered") if e["type"] == "task"]
    assert order == ["f", "b", "c"]


def test_finally_runs_on_success_and_keeps_body_result(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          try: f
          finally: c
    """)
    d.report("f", "rework")
    assert d.tasks() == ["c"]
    d.do("c")
    assert d.st["outcome"] == "rework"


def test_raise_routes_to_catch(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          try:
            seq:
              - a
              - {raise: oops}
              - b
          catch: {oops: c}
    """)
    d.do("a")
    assert d.tasks() == ["c"]


def test_on_mapping_continue_and_break(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          id: L
          loop:
            while: "true"
            max: 5
            do:
              seq:
                - {seq: [f], on: {rework: {continue: L}, fail: {break: L}}}
                - a
    """)
    d.report("f", "rework")
    assert d.tasks() == ["f"]  # continue skipped a
    d.report("f", "fail")
    assert d.st["status"] == "done"


def test_break_runs_finally_on_the_way(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          id: L
          loop:
            while: "true"
            max: 5
            do:
              try:
                seq: [a, {break: L}]
              finally: c
    """)
    d.do("a")
    assert d.tasks() == ["c"]
    d.do("c")
    assert d.st["status"] == "done"


def test_return_ends_scope_with_outcome_and_bind(tmp_path):
    d = Drv(tmp_path, TASKS + """
        procedures:
          p:
            params: {x: {}}
            returns: {found: {v: int}}
            body:
              seq:
                - a
                - {return: found, value: {v: "$params.x"}}
                - b
        body:
          try:
            seq:
              - {call: p, with: {x: 5}, bind: got}
          catch: {found: c}
    """)
    d.do("a")
    assert d.tasks() == ["c"]
    assert d.state()["data"]["got"] == {"v": 5}


def test_end_finishes_run(tmp_path):
    d = Drv(tmp_path, TASKS + "body: {seq: [a, end, b]}\n")
    d.do("a")
    assert d.st["status"] == "done"


def test_scope_params_render(tmp_path):
    d = Drv(tmp_path, """
        procedures:
          p:
            params: {cmd: {}}
            nodes:
              run: {prompt: "run ${params.cmd}"}
            body: run
        body: {call: p, with: {cmd: "pytest -q"}}
    """)
    assert d.st["tasks"][0]["prompt"] == "run pytest -q"


def test_ensures_violation_turns_outcome_into_fail(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          land: {prompt: L, returns: {ok: {merge: "str?"}}}
        spec:
          ensures:
            land.ok: "$result.land.value.merge != null"
        body: land
    """)
    d.report("land", "ok", {})
    assert d.st["status"] == "failed"
    assert d.events("monitor_violation")[0]["key"] == "land.ok"


def test_wait_seconds_and_probe(tmp_path):
    d = Drv(tmp_path, TASKS + """
        body:
          seq:
            - wait: {seconds: 30}
            - wait: {probe: "check-it", poll: 10}
            - a
    """)
    assert d.st["waits"][0]["seconds"] == 30
    d.tick(T0 + 31)
    calls = []

    def runner(probe, cwd):
        calls.append(probe)
        return (1, "") if len(calls) < 2 else (0, "yes")

    d.tick(T0 + 32, runner)
    assert d.tasks() == [] and calls == ["check-it"]
    d.tick(T0 + 35, runner)  # poll interval not elapsed
    assert len(calls) == 1
    d.tick(T0 + 43, runner)
    assert d.tasks() == ["a"]


def _probe_upper_bound(tmp_path):
    return Drv(tmp_path, TASKS + """
        body:
          seq:
            - id: w
              wait: {probe: "check-it", poll: 60, seconds: 10, undecided_max: 1}
              on: {timeout: [], undecidable: []}
            - a
    """)


def test_a_probe_deadline_carries_the_last_not_yet_answer(tmp_path):
    """claunch-1uvx5.5: timeout's value names the last exit 1 and its output."""
    d = _probe_upper_bound(tmp_path)
    d.tick(T0 + 1, lambda probe, cwd: (1, "not yet: x"))
    assert d.tasks() == []
    d.tick(T0 + 12, lambda probe, cwd: (0, "never asked"))
    assert d.tasks() == ["a"]
    result = d.state()["result"]["w"]
    assert result["outcome"] == "timeout"
    value = result["value"]
    assert value["exit"] == 1 and value["output"] == "not yet: x"
    assert value["polls"] == 1


def test_a_probe_never_asked_before_its_deadline_is_asked_first(tmp_path):
    """claunch-1uvx5.5: the first tick after the deadline still measures, and
    its answer is applied before the timeout -- a timeout means no 0 within
    seconds, which a probe never asked has not said."""
    d = _probe_upper_bound(tmp_path)
    calls = []

    def runner(probe, cwd):
        calls.append(probe)
        return 0, "yes"

    d.tick(T0 + 60, runner)
    assert calls == ["check-it"]
    assert d.tasks() == ["a"]
    assert d.state()["result"]["w"]["outcome"] == "ok"


def test_group_fork_limit_and_settle(tmp_path):
    d = Drv(tmp_path, TASKS + """
        procedures:
          sub:
            params: {n: {}}
            nodes:
              m: {prompt: "member ${params.n}"}
            body: m
        body:
          group: {name: g, run: sub, limit: 2, do: a}
    """)
    st = runtime.fork("g", {"n": 1}, **d.kw())
    runtime.fork("g", {"n": 2}, **d.kw())
    with pytest.raises(runtime.FlowError, match="limit"):
        runtime.fork("g", {"n": 3}, **d.kw())
    d.status()
    assert sorted(t["prompt"] for t in d.st["tasks"] if t["label"] == "m") == \
        ["member 1", "member 2"]
    d.do("a")
    with pytest.raises(runtime.FlowError, match="joining"):
        runtime.fork("g", {"n": 3}, **d.kw())
    for t in [t for t in d.st["tasks"] if t["label"] == "m"]:
        d.report(t["instance"])
    assert d.st["status"] == "done"
    assert len(d.st["value"]["members"]) == 2
    assert d.events("group_fork") and d.events("group_settled")
    assert st["forked"]["member"]


def test_group_member_reads_its_own_result_under_a_shared_label(tmp_path):
    # claunch-vmv24: both members report 'file' before either returns; each
    # member's return reads the 'file' it reported, not the last one reported
    d = Drv(tmp_path, TASKS + """
        procedures:
          sub:
            params: {n: {}}
            nodes:
              file: {prompt: "file ${params.n}", returns: {ok: {issue: str}}}
              pick: {prompt: "pick ${params.n}"}
            body: [file, pick, {return: ok, value: {issue: "$result['file'].value.issue"}}]
        body:
          group: {name: g, run: sub, do: a}
    """)
    runtime.fork("g", {"n": 1}, **d.kw())
    runtime.fork("g", {"n": 2}, **d.kw())
    d.status()
    files = {t["prompt"]: t["instance"] for t in d.st["tasks"] if t["label"] == "file"}
    d.report(files["file 1"], "ok", {"issue": "x-1"})
    d.report(files["file 2"], "ok", {"issue": "x-2"})
    for t in [t for t in d.st["tasks"] if t["label"] == "pick"]:
        d.report(t["instance"])
    d.do("a")
    assert d.st["status"] == "done"
    assert [m["value"]["issue"] for m in d.st["value"]["members"]] == ["x-1", "x-2"]
    # the run-wide table still keeps the last report under the label
    assert d.state()["result"]["file"]["value"] == {"issue": "x-2"}


def test_parallel_foreach_item_reads_its_own_result(tmp_path):
    d = Drv(tmp_path, """
        data: {xs: [1, 2]}
        procedures:
          sub:
            params: {n: {}}
            nodes:
              s: {prompt: "s=${params.n}", returns: {ok: {sq: int}}}
              t: {prompt: "t=${params.n}"}
            body: [s, t, {return: ok, value: {sq: "$result.s.value.sq"}}]
        body:
          foreach: {in: "$data.xs", concurrent: true, do: {call: sub, with: {n: "$item"}}}
    """)
    for t in [t for t in d.st["tasks"] if t["label"] == "s"]:
        n = int(t["prompt"].split("=")[1])
        d.report(t["instance"], "ok", {"sq": n * n})
    for t in [t for t in d.st["tasks"] if t["label"] == "t"]:
        d.report(t["instance"])
    assert d.st["status"] == "done"
    assert d.st["value"] == [{"sq": 1}, {"sq": 4}]


SUBAGENT_CAPS = {"subagent.spawn": True, "mcp.claunch": True}


def test_subagent_delegation_brief_and_submit(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          scan: {prompt: "scan ${params.area}", returns: {ok: {hits: int}}, effects: [fs.read],
                 executor: [subagent, inline]}
          after: {prompt: after}
        params:
          area: {default: src}
        body: [scan, after]
    """, caps=SUBAGENT_CAPS)
    assert d.tasks() == []
    dl = d.st["delegations"][0]
    assert dl["executor"] == "subagent" and dl["status"] == "pending"
    assert dl["brief"]["tasks"][0]["prompt"] == "scan src"
    assert dl["brief"]["returns"] == {"ok": {"hits": "int"}}
    with pytest.raises(runtime.FlowError, match="refused"):
        runtime.delegate_submit(dl["id"], "ok", {"hits": "many"}, **d.kw())
    assert d.state()["delegations"][dl["id"]]["attempts"] == 1
    d.st = runtime.delegate_submit(dl["id"], "ok", {"hits": 3}, **d.kw())
    assert d.tasks() == ["after"]
    rec = d.state()["delegations"][dl["id"]]
    assert rec["status"] == "returned"
    assert json.loads(open(rec["receipt"]).read())["value"] == {"hits": 3}
    assert d.events("delegate_returned")


def test_subagent_second_invalid_result_fails_node(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          scan: {prompt: s, returns: {ok: {hits: int}}, executor: [subagent]}
        body: scan
    """, caps=SUBAGENT_CAPS)
    did = d.st["delegations"][0]["id"]
    with pytest.raises(runtime.FlowError):
        runtime.delegate_submit(did, "nope", None, **d.kw())
    d.st = runtime.delegate_submit(did, "nope", None, **d.kw())
    assert d.st["status"] == "failed"
    assert d.events("delegate_failed")


def test_subagent_receipt_path_submit(tmp_path, monkeypatch):
    d = Drv(tmp_path, """
        nodes:
          a: {prompt: A}
          b: {prompt: B}
        body:
          seq:
            - {seq: [a, b], executor: [subagent], id: pair}
    """, caps=SUBAGENT_CAPS)
    dl = d.st["delegations"][0]
    assert [t["label"] for t in dl["brief"]["tasks"]] == ["a", "b"]
    outside = tmp_path / "r.json"
    outside.write_text(json.dumps({"outcome": "ok", "value": {}}))
    with pytest.raises(runtime.FlowError, match="receipt .* refused"):
        runtime.delegate_submit(dl["id"], receipt_path=str(outside), **d.kw())
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(scratch))
    receipt = scratch / "r.json"
    receipt.write_text(json.dumps({"outcome": "ok", "value": {}}))
    d.st = runtime.delegate_submit(dl["id"], receipt_path=str(receipt), **d.kw())
    assert d.st["status"] == "done"


def test_session_without_dispatcher_falls_back_and_journals(tmp_path):
    executors.register(None)
    d = Drv(tmp_path, """
        nodes:
          t: {prompt: T, executor: [session, subagent, inline]}
        body: t
    """, caps={"session.spawn": True, "subagent.spawn": True})
    fb = d.events("fallback")
    assert any(e["route"] == "session -> subagent" for e in fb)
    assert d.st["delegations"][0]["executor"] == "subagent"


def test_missing_caps_fall_back_to_inline(tmp_path):
    d = Drv(tmp_path, """
        nodes:
          t: {prompt: T, executor: [session, subagent]}
        body: t
    """, caps={})
    assert d.tasks() == ["t"]
    causes = {e["cause"] for e in d.events("fallback")}
    assert {"session.spawn", "subagent.spawn"} <= causes


def test_session_with_dispatcher_is_queued(tmp_path):
    seen = []
    executors.register(lambda rec, run: seen.append(rec["id"]) or "running")
    try:
        d = Drv(tmp_path, """
            nodes:
              t: {prompt: T, executor: [session]}
            body: t
        """, caps={"session.spawn": True})
    finally:
        executors.register(None)
    assert seen == ["d1"] and d.st["delegations"][0]["status"] == "running"


def test_abort_and_restart_archives(tmp_path):
    d = Drv(tmp_path, TASKS + "body: a\n")
    with pytest.raises(runtime.FlowError, match="still"):
        Drv(tmp_path, TASKS + "body: a\n")
    d.st = runtime.abort("stop", **d.kw())
    assert d.st["status"] == "aborted"
    Drv(tmp_path, TASKS + "body: b\n")
    assert len(RunStore(str(tmp_path), "t").archived()) == 1


def test_rule_lookup(tmp_path):
    d = Drv(tmp_path, """
        rules:
          r1: {text: never merge, why: incident, deliver: [a]}
        nodes:
          a: {prompt: A}
        body: a
    """)
    assert d.st["tasks"][0]["rules"] == [{"id": "r1", "text": "never merge"}]
    assert runtime.rule("r1", cwd=d.cwd, scope="t")["why"] == "incident"
