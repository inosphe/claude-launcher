"""flow_report with several steps (claunch-1uvx5.3): results already in hand
for consecutive nodes applied in one call, each through the same checks and
journal path as its own call, stopping at the first refusal and at every
place separate calls would have had to wait."""

from __future__ import annotations

import json
import textwrap

import pytest

from claude_launcher import mcp_server
from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2 import mcp as cflow2_mcp

T0 = 1_000_000.0

CHAIN = """
nodes:
  a: {prompt: A, returns: {ok: {n: int}}}
  b: {prompt: B}
  c: {prompt: C}
body:
  seq:
    - a
    - id: pick1
      choose:
        options:
          go: {then: []}
          stop: {then: end}
    - id: pick2
      choose:
        require_reason: true
        options:
          on: {then: b}
          off: {then: end}
    - c
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _start(path, src, scope="t"):
    path.mkdir(parents=True, exist_ok=True)
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    runtime.start(chart, cwd=str(path), scope=scope, caps={}, now=T0)
    return {"cwd": str(path), "scope": scope, "now": T0}


def _journal(kw):
    return runtime.journal(cwd=kw["cwd"], scope=kw["scope"])


def _shape(entries):
    """A journal without what differs between two runs of the same steps:
    the run's id, and clock fields (the steps run at the same ``now``)."""
    drop = {"run", "run_id", "ts", "at", "time", "seq", "id"}
    return [{k: v for k, v in e.items() if k not in drop} for e in entries]


def _labels(st, key="tasks"):
    return [x["label"] for x in st.get(key) or []]


STEPS = [
    {"node": "a", "value": {"n": 1}, "text": "did a",
     "select": {"node": "pick1", "option": "go", "reason": "a passed"}},
    {"node": "pick2", "option": "on", "reason": "a passed twice"},
]


def test_steps_apply_in_order_with_the_journal_of_separate_calls(tmp_path):
    one = _start(tmp_path / "one", CHAIN)
    runtime.report("a", "ok", {"n": 1}, "did a", **one)
    runtime.select("pick1", "go", "a passed", **one)
    sep = runtime.select("pick2", "on", "a passed twice", **one)

    two = _start(tmp_path / "two", CHAIN)
    out = runtime.report_steps(runtime.batch_steps(STEPS), **two)

    assert out["batch"] == {"applied": 3, "of": 3, "steps": [
        {"step": 1, "node": "a", "outcome": "ok"},
        {"step": 2, "node": "pick1", "option": "go"},
        {"step": 3, "node": "pick2", "option": "on"}]}
    assert _labels(out) == _labels(sep) == ["b"]
    assert _shape(_journal(two)) == _shape(_journal(one))
    assert [e["event"] for e in _journal(two)].count("reported") == 1


def test_a_refused_later_step_stops_the_batch_and_keeps_what_applied(tmp_path):
    kw = _start(tmp_path, CHAIN)
    steps = runtime.batch_steps([
        {"node": "a", "value": {"n": 1}, "select": {"node": "pick1", "option": "go"}},
        {"node": "c", "text": "c is not open"},
        {"node": "pick2", "option": "on", "reason": "never reached"},
    ])
    out = runtime.report_steps(steps, **kw)
    batch = out["batch"]
    assert batch["applied"] == 2 and batch["of"] == 4
    assert batch["stopped"]["step"] == 3 and batch["stopped"]["node"] == "c"
    assert "no active task 'c'" in batch["stopped"]["refused"]
    assert _labels(out) == [] and [c["label"] for c in out["choices"]] == ["pick2"]
    events = [e["event"] for e in _journal(kw)]
    assert events.count("reported") == 1 and "selected" not in events[-1:]


def test_a_refused_first_step_applies_nothing(tmp_path):
    kw = _start(tmp_path, CHAIN)
    before = _journal(kw)
    steps = runtime.batch_steps([
        {"node": "a", "value": {"n": "x"}},
        {"node": "pick1", "option": "go", "reason": "r"},
    ])
    with pytest.raises(runtime.FlowError, match="step 1 of 2 refused, nothing applied"):
        runtime.report_steps(steps, **kw)
    assert _journal(kw) == before


def test_a_refused_option_stops_at_that_pick(tmp_path):
    kw = _start(tmp_path, CHAIN)
    steps = runtime.batch_steps([
        {"node": "a", "value": {"n": 1}, "select": {"node": "pick1", "option": "go"}},
        {"node": "pick2", "option": "on"},  # require_reason, none given
        {"node": "b"},
    ])
    out = runtime.report_steps(steps, **kw)
    assert out["batch"]["applied"] == 2
    assert "requires a reason" in out["batch"]["stopped"]["refused"]
    assert [c["label"] for c in out["choices"]] == ["pick2"]


@pytest.mark.parametrize("src, why", [
    ("""
     nodes:
       a: {prompt: A}
       b: {prompt: B}
     body:
       seq:
         - a
         - id: gate
           choose:
             chooser: user
             options:
               go: {then: b}
               stop: {then: end}
     """, "a person's choice"),
    ("""
     nodes:
       a: {prompt: A}
       b: {prompt: B, ask: {prompt: "ok?", otherwise: human}}
     body: [a, b]
     """, "an ask"),
    ("""
     nodes:
       a: {prompt: A}
       b: {prompt: B}
     body:
       seq:
         - a
         - wait: {seconds: 30}
         - b
     """, "a wait"),
])
def test_a_batch_stops_where_the_run_waits(tmp_path, src, why):
    """A gate, an ask or a wait opened by a step ends the batch there: the
    step after it is not tried, even when it would be refused anyway."""
    kw = _start(tmp_path, src)
    nxt = {"node": "gate", "option": "go", "reason": "r"} if "chooser" in src \
        else {"node": "b", "text": "b"}
    out = runtime.report_steps(runtime.batch_steps([{"node": "a"}, nxt]), **kw)
    assert out["batch"]["applied"] == 1
    assert why in out["batch"]["stopped"]["why"]
    assert out["batch"]["stopped"]["step"] == 2
    events = [e["event"] for e in _journal(kw)]
    assert events.count("reported") == 1 and "selected" not in events


def test_a_batch_stops_at_a_verify(tmp_path):
    kw = _start(tmp_path, """
        nodes:
          a: {prompt: A, verify: check}
          b: {prompt: B}
        body: [a, b]
    """)
    steps = runtime.batch_steps([{"node": "a"}, {"node": "b"}])
    out = runtime.report_steps(steps, verify_runner=lambda *a: (0, "fine"), **kw)
    assert out["batch"]["applied"] == 1 and "verifying" in out["batch"]["stopped"]["why"]
    runtime.verify_join(30)
    st = runtime.status(**kw)
    assert _labels(st) == ["b"]
    assert not [e for e in _journal(kw) if e["event"] == "reported" and e["node"] == "b"]


def test_pre_existing_waits_do_not_stop_a_batch(tmp_path):
    """Only what a step opens stops the batch: a wait standing on a parallel
    branch before the call was there for the separate calls too."""
    kw = _start(tmp_path, """
        nodes:
          a: {prompt: A}
          b: {prompt: B}
        body:
          concurrent:
            settle: all
            branches:
              w: {wait: {seconds: 999}}
              x:
                seq:
                  - a
                  - id: pick
                    choose:
                      options:
                        go: {then: b}
    """)
    assert runtime.status(**kw)["waits"]
    out = runtime.report_steps(runtime.batch_steps(
        [{"node": "a", "select": {"node": "pick", "option": "go"}}]), **kw)
    assert out["batch"]["applied"] == 2 and "stopped" not in out["batch"]


def test_a_task_on_its_first_visit_stops_the_batch_with_its_brief(tmp_path):
    """A later report step may not report a task the driver has never been
    given: the step before opened it, so its prompt, done_when and returns
    reach the driver only in this reply."""
    kw = _start(tmp_path, """
        nodes:
          a: {prompt: A}
          b: {prompt: "do B carefully", done_when: "B is done", returns: {ok: {n: int}}}
        body: [a, b]
    """)
    out = runtime.report_steps(runtime.batch_steps(
        [{"node": "a"}, {"node": "b", "value": {"n": 1}}]), **kw)
    assert out["batch"]["applied"] == 1
    assert out["batch"]["stopped"]["step"] == 2
    assert "first visit" in out["batch"]["stopped"]["why"]
    (task,) = out["tasks"]
    assert task["label"] == "b" and task["prompt"].startswith("do B carefully")
    assert task["done_when"] == "B is done" and task["returns"]
    assert not [e for e in _journal(kw) if e["event"] == "reported" and e["node"] == "b"]


REWORK = """
nodes:
  work: {prompt: W}
  review: {prompt: R, returns: {ok: {again: bool}}}
body:
  loop:
    while: "$data.r == null or $data.r.again"
    max: 5
    do: {seq: [work, review], bind: r}
"""


def test_a_revisited_task_in_a_rework_loop_is_applied(tmp_path):
    kw = _start(tmp_path, REWORK)
    out = runtime.report_steps(runtime.batch_steps(
        [{"node": "work"}, {"node": "review", "value": {"again": True}}]), **kw)
    assert out["batch"]["applied"] == 1  # review: first visit
    assert _labels(out) == ["review"]
    out = runtime.report_steps(runtime.batch_steps([
        {"node": "review", "value": {"again": True}},
        {"node": "work", "text": "reworked"},          # second visit: given before
        {"node": "review", "value": {"again": False}},
    ]), **kw)
    assert out["batch"]["applied"] == 3 and "stopped" not in out["batch"]
    assert out["status"] == "done"


def test_a_batch_stops_at_a_mutex_held_elsewhere(tmp_path):
    """A step that enters a mutex another run holds leaves the run waiting
    on the resource: the batch stops there."""
    holder = """
        nodes:
          hold: {prompt: H}
        body:
          - mutex: {name: batchkey, scope: machine, wait: 300, do: [hold]}
    """
    path = tmp_path / "proj"
    path.mkdir()
    for scope, src in (("h1", holder), ("w1", """
        nodes:
          a: {prompt: A}
          b: {prompt: B}
        body:
          - a
          - mutex: {name: batchkey, scope: machine, wait: 300, do: [b]}
    """)):
        chart = frontend.compile_text("cflow: 2\nname: " + scope + "\n" + textwrap.dedent(src))
        runtime.start(chart, cwd=str(path), scope=scope, caps={}, driver=scope, now=T0)
    kw = {"cwd": str(path), "scope": "w1", "now": T0}
    out = runtime.report_steps(runtime.batch_steps([{"node": "a"}, {"node": "b"}]), **kw)
    assert out["batch"]["applied"] == 1
    assert "a wait" in out["batch"]["stopped"]["why"]
    assert [w["kind"] for w in out["waits"]] == ["resource"]


def test_malformed_steps_are_refused_whole(tmp_path):
    with pytest.raises(runtime.FlowError, match="step 2 needs 'node'"):
        runtime.batch_steps([{"node": "a"}, {"text": "no node"}])
    with pytest.raises(runtime.FlowError, match="takes only"):
        runtime.batch_steps([{"node": "a", "reason": "a report has no reason"}])
    with pytest.raises(runtime.FlowError, match="'select' must be an object"):
        runtime.batch_steps([{"node": "a", "select": "go"}])
    with pytest.raises(runtime.FlowError, match="non-empty"):
        runtime.batch_steps([])


# -- the MCP tool ----------------------------------------------------------------

DEF = """\
cflow: 2
name: demo2
description: demo
nodes:
  first: {prompt: first, returns: {ok: {n: int}}}
  second: {prompt: second}
body:
  seq:
    - first
    - id: go-or-stop
      choose:
        options:
          go: {then: second}
          stop: {then: end}
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    d = tmp_path / "proj"
    (d / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    (d / ".claunch" / "workflows" / "v2" / "demo2.yaml").write_text(DEF, encoding="utf-8")
    monkeypatch.chdir(d)
    return d


def _call(name, args):
    resp = mcp_server.SERVER.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    result = resp["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        return None, text
    return json.loads(text), None


def test_schema_offers_select_and_steps():
    tool = next(t for t in cflow2_mcp.TOOLS if t["name"] == "flow_report")
    props = tool["inputSchema"]["properties"]
    assert props["steps"]["type"] == "array" and props["select"]["type"] == "object"
    assert "required" not in tool["inputSchema"]


def test_report_with_select_in_one_call(project):
    _call("flow_start", {"workflow": "demo2"})
    st, err = _call("flow_report", {"node": "first", "value": {"n": 1}, "text": "t",
                                    "select": {"node": "go-or-stop", "option": "go",
                                               "reason": "first passed"}})
    assert err is None, err
    assert st["batch"]["applied"] == 2 and "stopped" not in st["batch"]
    assert _labels(st) == ["second"]
    st, err = _call("flow_report", {"steps": [{"node": "second", "text": "done"}]})
    assert err is None and st["status"] == "done"


def test_report_steps_stop_is_in_the_reply(project):
    _call("flow_start", {"workflow": "demo2"})
    st, err = _call("flow_report", {"node": "first", "value": {"n": 1},
                                    "steps": [{"node": "nope", "option": "go"}]})
    assert err is None, err
    assert st["batch"]["applied"] == 1
    assert "no active choice 'nope'" in st["batch"]["stopped"]["refused"]
    assert st["choices"][0]["options"][0]["name"] == "go"


def test_the_single_report_shape_is_unchanged(project):
    _call("flow_start", {"workflow": "demo2"})
    st, err = _call("flow_report", {"node": "first", "value": {"n": 1}})
    assert err is None and "batch" not in st
    _, err = _call("flow_report", {"node": "first", "value": {"n": 1}})
    assert err and "no active task" in err and "step 1" not in err
