"""``plan-wait-unclear`` shows what the gate said, and is raised as urgent
(claunch-t9m6j.1).

The ask opens when gate ``plan-waiting`` could not tell three times in a row.
It used to say only that -- s6451-x stood there with no open decision in its
plan, and the reason (``round not open: ... is round <run>/3, not <run>/1``)
was readable only in the run journal of that session's worktree. The three
waits that lead to the ask now bind their result (``bind: plan_gate``) and the
ask's text carries the exit code and the gate's output.

Two halves, as in ``test_plan_wait_round_not_open``: the packaged definition
declares it (the fragile half -- dropping a ``bind`` fails nothing else), and
the engine does what the declaration relies on (a wait's ``undecidable`` value
is bound before the handler's ask renders its prompt).
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import frontend, layers, runtime

T0 = 1_000_000.0

#: The waits whose ``undecidable`` handler stands ``plan-wait-unclear``.
# record-plan-wait: the design·investigation rounds' stop before wrapup (claunch-az237.14)
GATE_WAITS = ("plan-wait", "closure-wait", "closure-pause-wait", "record-plan-wait")


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _chart():
    return layers.load_file(layers.live_package_dir() / "improv-worker-v2.yaml")


def _labelled(chart, label):
    hits = [n for n in chart.nodes.values() if n.label == label]
    assert hits, label
    return hits


def test_the_ask_is_urgent_and_reads_the_bound_gate_result():
    for node in _labelled(_chart(), "plan-wait-unclear"):
        ask = node.get("ask")
        assert ask["urgent"] is True, node.id
        assert ask["otherwise"] == "human", node.id
        for ref in ("${data.plan_gate.exit}", "${data.plan_gate.output}"):
            assert ref in ask["prompt"], (node.id, ref)
        # the answers did not change
        names = sorted(o["name"] if isinstance(o, dict) else o
                       for o in ask["options"])
        assert names == ["keep-waiting", "proceed"], (node.id, ask["options"])


def _wait_above(chart, node):
    """The wait whose handler ``node`` sits in: the first wait up the tree."""
    seen = set()
    while node.parent and node.parent not in seen:
        seen.add(node.parent)
        node = chart.node(node.parent)
        if node.type == "wait":
            return node
    return None


def test_every_wait_that_leads_to_the_ask_binds_its_result():
    """Each place the ask stands is under one of the three gate waits, and
    that wait binds ``plan_gate`` -- an ask under a fourth wait without the
    bind would print another wait's output."""
    chart = _chart()
    above = {}
    for node in _labelled(chart, "plan-wait-unclear"):
        wait = _wait_above(chart, node)
        assert wait is not None, node.id
        above[node.id] = wait
    assert {w.label for w in above.values()} == set(GATE_WAITS), \
        {k: w.label for k, w in above.items()}
    for wait in above.values():
        assert wait.bind == "plan_gate", wait.id
        assert "plan-waiting" in wait.get("probe"), wait.id
        assert (wait.on or {}).get("undecidable"), wait.id


SMALL = """\
cflow: 2
name: t
data:
  plan_gate: {exit: null, output: null, undecided: null}
nodes:
  unclear:
    ask:
      prompt: |
        gate exit ${data.plan_gate.exit} after ${data.plan_gate.undecided}:
        ${data.plan_gate.output}
      otherwise: human
      urgent: true
      options:
        keep-waiting: {outcome: ok, description: wait again}
        proceed: {outcome: skipped, description: go on}
    prompt: wait for the answer
  done: {prompt: D}
body:
  - id: gate
    bind: plan_gate
    wait: {probe: "check", poll: 1, undecided_max: 3}
    on:
      undecidable:
        try: [unclear]
        catch: {ok: [], skipped: []}
  - done
"""


def test_the_ask_text_carries_what_the_gate_printed(tmp_path):
    """The engine half: the wait's undecidable value is in ``data`` by the
    time the handler's ask is opened, so the person reads the gate's words."""
    cwd = str(tmp_path)
    runtime.start(frontend.compile_text(textwrap.dedent(SMALL)), cwd=cwd, scope="t",
                  caps={}, now=T0)
    said = "round not open: the plan of s1 is round r1/3, not r1/1"

    def runner(cmd, cwd, env=None):
        return (3, said)
    st = None
    for k in range(3):
        st = runtime.wait_tick(T0 + 10 * (k + 1), runner, cwd=cwd, scope="t")
    (ask,) = st["asks"]
    assert ask["urgent"] is True
    assert said in ask["prompt"]
    assert "gate exit 3 after 3" in ask["prompt"]
    assert "${" not in ask["prompt"]
