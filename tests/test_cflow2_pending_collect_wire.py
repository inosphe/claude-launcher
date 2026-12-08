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
import json
import os
import pathlib
import sys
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


def _guard():
    """The guard the canonical definition actually carries. The runtime tests
    below use this string rather than their own copy, so a guard that reads
    the wrong path of the ``run`` record fails here, not in a round."""
    return _yaml()["procedures"]["pending-verdict-one"]["nodes"]["verdict"]["do"][1]["when"]


def test_the_guard_reads_the_value_of_the_run_record():
    # ``do: run`` binds {code, stdout, stderr, value}; a guard on ``.verdict``
    # never matches and the green row is left where it was (the review finding).
    guard = _guard()
    assert "$data.pending_verdict.value.verdict" in guard


def _judge_chart(tmp_path, verdict: str):
    """The canonical node's shape: a finished row, a JSON verdict read from a
    file (what ``pending_verdict.py`` prints), and the guarded set."""
    payload = tmp_path / "verdict.json"
    payload.write_text(json.dumps({"verdict": verdict, "why": "test"}), encoding="utf-8")
    # Forward slashes: the path goes inside a double-quoted YAML scalar, where
    # a Windows backslash (``C:\t\...``) is read as an escape and refused.
    path = payload.as_posix().replace("'", "")
    # The reader: ``cat`` on POSIX. On Windows ``cat`` is Git's usr/bin
    # binary, on the PATH of a Git Bash shell but not on the daemon's that runs
    # the sweep, where ``run`` failed with ``cannot execute 'cat'`` and the run
    # ended failed (claunch-tbsay.1.1.4.2.1.1.2); this interpreter reads the
    # file there instead.
    reader = "'cat'"
    if os.name == "nt":
        script = tmp_path / "cat.py"
        script.write_text("import sys\nsys.stdout.write(open(sys.argv[1], encoding='utf-8').read())\n",
                          encoding="utf-8")
        exe = pathlib.Path(sys.executable).as_posix().replace("'", "")
        reader = "'%s'\", \"'%s'" % (exe, script.as_posix().replace("'", ""))
    body = """
    nodes:
      seed:
        executor: [engine]
        effects: [state.write]
        do:
          - push:
              to: pending_tests
              item: {branch: "'b1'", done: "'D'", receipt: "'R'", tip: "'T'"}
            at: enter
          - set: {in: pending_tests, key: "'b1'", fields: {status: "'finished'"}}
            at: enter
      judge:
        executor: [engine]
        effects: [process.run, state.write]
        do:
          - run:
              cmd: ["__READER__", "'__PATH__'"]
              into: pending_verdict
              parse: json
              allow_exit: [0]
            at: enter
          - set:
              in: pending_tests
              key: "'b1'"
              fields: {status: "'green'"}
            when: '__GUARD__'
            at: enter
    body: {seq: [seed, judge]}
    """
    text = (body.replace("__READER__", reader).replace("__PATH__", path)
            .replace("__GUARD__", _guard()))
    return _chart(text, "")


def _row(tmp_path):
    state = RunStore(str(tmp_path), "t").load_state()
    items = ((state.get("collections") or {}).get("pending_tests") or {}).get("items") or []
    return {r.get("branch"): r for r in items}


def _run(tmp_path, verdict: str):
    runtime.start(_judge_chart(tmp_path, verdict), cwd=str(tmp_path), scope="t",
                  caps={}, driver="drv", now=T0, force=True)
    return RunStore(str(tmp_path), "t").load_state()


def test_a_green_verdict_moves_the_finished_row_without_a_report(tmp_path):
    state = _run(tmp_path, "green")
    assert state["status"] == "done"
    assert state["result"]["judge"]["outcome"] == "ok"
    # no report: the engine finished the node on its own
    assert state["result"]["judge"].get("value") is None
    assert _row(tmp_path)["b1"]["status"] == "green"


def test_a_red_verdict_leaves_the_finished_row_alone(tmp_path):
    _run(tmp_path, "red")
    # the row is still there for the agent task, not moved to green
    assert _row(tmp_path)["b1"]["status"] == "finished"


# -- the measurement kind reaches the judge (claunch-dkoie) -------------------


def test_the_boundary_passes_the_rows_measure_to_the_judge():
    """The judge has to know which measurement filed the receipt: a preview
    receipt's tree is a landing merge, so the targeted tip-tree rule would
    call it stale. The loop hands each row's ``measure``/``target_tip`` to
    the procedure, and the command carries both to ``pending_verdict.py``."""
    procs = _yaml()["procedures"]
    step = procs["pending-collect-run"]["body"][0]["try"][0]["foreach"]["do"][0]
    assert step["call"] == "pending-verdict-one"
    assert step["with"]["measure"] == "$row.measure"
    assert step["with"]["target_tip"] == "$row.target_tip"

    proc = procs["pending-verdict-one"]
    params = proc["params"]
    assert params["measure"]["default"] == ""
    assert params["target_tip"]["default"] == ""
    cmd = proc["nodes"]["verdict"]["do"][0]["run"]["cmd"]
    assert "'--measure'" in cmd and "$params.measure" in cmd
    assert "'--target-tip'" in cmd and "$params.target_tip" in cmd


def test_the_pending_item_schema_carries_the_measure():
    item = _yaml()["collections"]["pending_tests"]["item"]
    assert item["measure"] == "str?"
    assert item["target_tip"] == "str?"
