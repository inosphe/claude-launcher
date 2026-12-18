"""The run's visit limit counts a node under a loop per iteration
(claunch-1ltj1).

A loop bounds its own iterations with ``max``; the run-wide ``max_visits``
(default 200) must not stop its body first. It still guards a cycle inside
one iteration and a node entered again outside every loop -- in v2 that is a
person's forced move, there being no goto. ``$visits`` keeps the run's count.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import check, executors, frontend, ir, runtime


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


def _compile(src):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


class Drv:
    def __init__(self, tmp_path, src):
        self.cwd = str(tmp_path)
        self.now = T0
        self.st = runtime.start(_compile(src), cwd=self.cwd, scope=SCOPE, caps={}, now=T0)

    def kw(self):
        return {"cwd": self.cwd, "scope": SCOPE, "now": self.now}

    def tasks(self):
        return sorted(t["label"] for t in self.st.get("tasks", []))

    def report(self, label, outcome="ok", value=None):
        (iid,) = [t["instance"] for t in self.st["tasks"] if t["label"] == label]
        self.st = runtime.report(iid, outcome, value, **self.kw())
        return self.st

    def move(self, target):
        self.st = runtime.force_move(target, "again", **self.kw())
        return self.st


# The shape of milestone-scheduler-v2's schedule loop, the one that stopped
# on 2026-12-11 (shelter-zero-2-f12090201-sched@main): each iteration enters
# schedule.do, dispatch, schedule.do.1 and the wake race with its timer,
# woke and stop branches once, and each of them parked at entry 201 while
# the loop's own max was 5000. The person extended five times.
SCHED = """
    nodes:
      dispatch:
        prompt: D
        returns: {ok: {next: str}}
      woke: {prompt: W}
    body:
      id: milestone
      loop:
        while: "true"
        max: 200
        do:
          - id: schedule
            loop:
              while: "true"
              max: 5000
              do:
                - dispatch
                - cond:
                    - if: "$result.dispatch.value.next == 'done'"
                      then: {break: schedule}
                    - else:
                        id: wake
                        concurrent:
                          settle: race
                          branches:
                            timer:
                              wait: {seconds: 600}
                            event: woke
                            stop:
                              choose:
                                chooser: [user]
                                prompt: stop?
                                options:
                                  stop: {description: stop it, then: [end]}
"""


def test_the_scheduler_shape_runs_past_the_visit_limit(tmp_path):
    d = Drv(tmp_path, SCHED)
    rounds = 250
    for i in range(rounds):
        d.report("dispatch", value={"next": "wake"})
        assert "woke" in d.tasks(), (i, d.st.get("reason"), d.st.get("visit_limits"))
        d.now += 600
        d.st = runtime.wait_tick(d.now, cwd=d.cwd, scope=SCOPE)
        assert d.st["status"] == "running", (i, d.st.get("reason"), d.st.get("visit_limits"))
        assert d.tasks() == ["dispatch"], (i, d.tasks())
    assert not d.st.get("visit_limits")
    visits = runtime.Run.load(runtime.RunStore(d.cwd, SCOPE)).state["visits"]
    # $visits keeps the run's count across iterations
    keys = {k: v for k, v in visits.items() if k.endswith("dispatch")}
    assert list(keys.values()) == [rounds + 1], keys
    assert sorted(visits.values())[-1] >= rounds + 1


INTRA = """
    nodes:
      a: {prompt: A}
      b: {prompt: B, force_target: true}
      c: {prompt: C}
    body:
      loop:
        while: "true"
        max: 1000
        do: {seq: [a, b, c]}
"""


def test_201_entries_in_one_iteration_stop_at_the_limit(tmp_path):
    d = Drv(tmp_path, INTRA)
    d.report("a")
    assert d.tasks() == ["b"]
    # entry 1 came with the seq; 199 forced moves bring it to 200 -- still in
    for _ in range(ir.DEFAULT_MAX_VISITS - 1):
        d.move("b")
        assert d.tasks() == ["b"], d.st.get("reason")
    d.move("b")  # entry 201 of b in this iteration
    assert d.st["reason"] == "visit_limit"
    (lim,) = d.st["visit_limits"]
    assert lim["visits"] == ir.DEFAULT_MAX_VISITS + 1
    assert lim["max"] == ir.DEFAULT_MAX_VISITS
    assert lim["per"] == "iteration" and lim["visits_total"] == ir.DEFAULT_MAX_VISITS + 1


def test_the_count_starts_again_with_the_next_iteration(tmp_path):
    d = Drv(tmp_path, "    max_visits: 3\n" + INTRA)
    d.report("a")
    d.move("b")
    d.move("b")  # three entries of b in iteration 1: at the limit, not past it
    d.report("b")
    d.report("c")
    # iteration 2: b's count is 1 again, though the run has entered it 4 times
    d.report("a")
    assert d.tasks() == ["b"]
    d.move("b")
    d.move("b")
    assert d.tasks() == ["b"], d.st.get("reason")
    d.move("b")
    assert d.st["reason"] == "visit_limit"
    (lim,) = d.st["visit_limits"]
    assert (lim["visits"], lim["max"], lim["visits_total"]) == (4, 3, 7)
    # a person's raise applies as before
    d.st = runtime.extend_visits(by=1, **d.kw())
    assert d.tasks() == ["b"]


OUTSIDE = """
    nodes:
      a: {prompt: A, force_target: true}
      z: {prompt: Z}
    body:
      seq: [a, z]
"""


def test_201_entries_outside_every_loop_stop_at_the_limit(tmp_path):
    d = Drv(tmp_path, OUTSIDE)
    for _ in range(ir.DEFAULT_MAX_VISITS - 1):
        d.move("a")
        assert d.tasks() == ["a"], d.st.get("reason")
    d.move("a")
    assert d.st["reason"] == "visit_limit"
    (lim,) = d.st["visit_limits"]
    assert lim["visits"] == ir.DEFAULT_MAX_VISITS + 1
    assert "per" not in lim and "visits_total" not in lim


def test_parallel_items_count_apart(tmp_path):
    d = Drv(tmp_path, """
        max_visits: 1
        inputs:
          xs: {type: list, default: ["1", "2", "3"]}
        nodes:
          a: {prompt: A}
        body:
          foreach: {in: "$data.inputs.xs", concurrent: true, max: 5, do: a}
    """)
    assert d.tasks() == ["a", "a", "a"], d.st.get("reason")
    assert not d.st.get("visit_limits")


# ``unbounded-visits`` (claunch-1ltj1): with every loop bounded by its max,
# max_visits: 0 leaves open only a node a forced move can enter again.


def test_max_visits_zero_without_force_targets_is_not_warned():
    chart = _compile("""
        max_visits: 0
        nodes:
          a: {prompt: A}
        body:
          loop: {while: "true", max: 5000, do: a}
    """)
    assert "unbounded-visits" not in [f.code for f in check.check(chart)]


def test_max_visits_zero_with_a_force_target_is_warned():
    chart = _compile("    max_visits: 0\n" + INTRA)
    (w,) = [f for f in check.check(chart) if f.code == "unbounded-visits"]
    assert "force_target" in w.message and "b" in w.message
    # the default limit is not warned, force targets or not
    assert "unbounded-visits" not in [f.code for f in check.check(_compile(INTRA))]
