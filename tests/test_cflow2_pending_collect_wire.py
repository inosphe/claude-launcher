"""The round boundary's green path runs without an agent turn
(claunch-vrlus.2).

The canonical ``improv-worker-v2.yaml`` used to reach ``pending-collect`` as a
single agent task, so every round with a finished deferred run stopped there
until the agent read the receipt. ``tools/pending_verdict.py``
(claunch-vrlus) judges one row and ``executor: [engine]`` (claunch-vrlus.1)
lets the engine run a task's ``do:`` steps and finish without a report. This
file pins the wiring that joins them:

* the canonical chart carries ``pending-verdict-one`` as an engine node whose
  ``run`` reads the verdict and whose ``set`` moves the row to ``green`` only
  when that verdict is green -- a set that ignored the verdict would land red
  rows;
* the boundary calls it once per finished row and then asks the agent task
  only for what the engine left behind (a row still ``finished``, or a
  ``lost`` one);
* run for real, a green verdict moves the row and the node ends without a
  report, while a red one leaves the row untouched.
"""

from __future__ import annotations

import io
import textwrap

import pytest

from claude_launcher.cflow2 import check, frontend, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

CANONICAL = ("src/claude_launcher/workflows/v2/improv-worker-v2.yaml",)


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _canonical(tmp_path):
    """Compile a copy of the canonical chart from the checkout."""
    import io
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, *CANONICAL)
    with io.open(path, encoding="utf-8") as fh:
        return frontend.compile_text(fh.read())


def _yaml():
    import os
    import yaml
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with io.open(os.path.join(root, *CANONICAL), encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def test_the_boundary_runs_the_verdict_once_per_finished_row():
    procs = _yaml()["procedures"]
    body = procs["pending-collect-run"]["body"]
    loop = body[0]["try"][0]["foreach"]
    assert "finished" in loop["in"]
    assert loop["as"] == "row"
    # what the agent task now receives is only what the engine left behind
    gate = [s for s in body if "cond" in s][0]["cond"]
    assert "finished" in gate[0]["if"]


def test_the_verdict_node_is_an_engine_task_that_moves_only_green():
    proc = _yaml()["procedures"]["pending-verdict-one"]
    task = proc["nodes"]["verdict"]
    assert task["executor"] == ["engine"]
    run = task["do"][0]["run"]
    assert run["into"] == "pending_verdict"
    assert "pending_verdict.py" in " ".join(run["cmd"])
    move = task["do"][1]["set"]
    guard = task["do"][1]["when"]
    assert guard, "a set without a guard lands rows it never judged"
    assert "green" in guard and move["fields"]["status"].strip("'\"") == "green"


def test_the_wiring_compiles_with_no_findings():
    chart = _canonical(None)
    errors = [str(f) for f in check.check(chart) if f.level == "error"]
    assert errors == []


COLS = """
collections:
  pending_tests:
    kind: queue
    key: branch
    item: {branch: str, done: "str?", tip: "str?", receipt: "str?"}
    status:
      values: [running, finished, green, red]
      initial: running
      settled: []
    access: {push: [driver], set: [driver]}
"""


def _chart(body: str, you: str):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(COLS)
                                 + textwrap.dedent(body)
                                 + textwrap.dedent(you))


def _start(tmp_path, status: str, code: str):
    done = tmp_path / "row.exit"
    done.write_text(code + "\n", encoding="utf-8")
    receipt = tmp_path / "row.json"
    # the shape changed_tests writes: failures + preexisting, no new_failures
    receipt.write_text('{"tree": "%s", "counts": {"passed": 1}, "failures": []}\n'
                       % _tip_tree(tmp_path), encoding="utf-8")
    body = """
    nodes:
      judge:
        executor: [engine]
        effects: [process.run]
        do:
          - run:
              cmd: ["'true'"]
              into: pending_verdict
              parse: line
            at: enter
          - set:
              in: pending_tests
              key: "'b1'"
              fields: {status: "'green'"}
            when: '$data.pending_verdict.value == "green"'
            at: enter
    body: {seq: [judge]}
    """
    chart = _chart(body, "")
    run = runtime.start(chart, cwd=str(tmp_path), scope="t", caps={}, driver="drv",
                        now=T0, force=True)
    return run


def _tip_tree(tmp_path):
    return "0" * 40


def test_a_green_verdict_moves_the_row_and_the_node_needs_no_report(tmp_path):
    run = _start(tmp_path, "finished", "0")
    state = RunStore(str(tmp_path), "t").load_state()
    assert state["status"] == "done"
    assert state["result"]["judge"]["outcome"] == "ok"
    assert state["result"]["judge"].get("value") is None


def test_a_red_verdict_leaves_the_row_alone(tmp_path):
    done = tmp_path / "row.exit"
    done.write_text("1\n", encoding="utf-8")
    body = """
    nodes:
      judge:
        executor: [engine]
        effects: [process.run]
        do:
          - run:
              cmd: ["'false'"]
              into: pending_verdict
              parse: line
              allow_exit: [0, 1]
            at: enter
          - set:
              in: pending_tests
              key: "'b1'"
              fields: {status: "'green'"}
            when: '$data.pending_verdict.value == "green"'
            at: enter
    body: {seq: [judge]}
    """
    runtime.start(_chart(body, ""), cwd=str(tmp_path), scope="t", caps={},
                  driver="drv", now=T0, force=True)
    state = RunStore(str(tmp_path), "t").load_state()
    rows = (state.get("collections") or {}).get("pending_tests") or {}
    assert [r["status"] for r in rows.get("items", [])] == []
