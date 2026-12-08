"""cflow v2 ``do: run`` -- a command's exit code and output become ``data``
values (claunch-s6559, docs/cflow-v2.md 2.7).

The contract this file pins:

* the compiler refuses the combinations the design keeps explicit (a run
  step without the ``process.run`` effect, ``select`` without ``parse``, a
  data path that is not one, a non-integer ``allow_exit``);
* a successful run binds ``{code, stdout, stderr, value, selected}`` at its
  ``into`` path, and the journal carries one ``do_run`` event;
* a non-zero exit listed in ``allow_exit`` is a verdict (the step succeeds
  and the code is a value), while one outside it fails the node;
* a parse failure, an absent ``select`` path and a timeout fail the node,
  and the record is still in ``data`` so the reason can be read;
* the existing push/set/remove/consume entries compile and run unchanged,
  and the collection checker addresses those entries only -- a chart that
  declares collections accepts run entries (claunch-s6559.1);
* the child runs with its own interpreter configuration, not the daemon's
  (``instance_manifest.INTERPRETER_ONLY_ENV``; claunch-q60zb);
* every step runs ``sys.executable`` and never an external binary, so the
  file passes with Git's ``usr/bin`` off PATH -- the shape the sweep runs it
  in (claunch-ydx1e).
"""

from __future__ import annotations

import json
import sys
import textwrap

import pytest

from claude_launcher.cflow2 import check, frontend, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _chart(body: str, cols: str = ""):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(cols)
                                 + textwrap.dedent(body))


def _start(tmp_path, body, cols=""):
    return runtime.start(_chart(body, cols), cwd=str(tmp_path), scope="t", caps={},
                         driver="drv", now=T0, force=True)


def _state(tmp_path):
    return RunStore(str(tmp_path), "t").load_state()


def _events(tmp_path):
    return [e for e in RunStore(str(tmp_path), "t").journal() if e["event"] == "do_run"]


def _cmd(*parts):
    """Render an argv as a cflow2 expression list.

    Each argv item of a ``do: run`` step is a cflow2 expression, so a string
    constant is quoted twice: JSON quotes for the YAML scalar, then the
    expression's own quoting inside it. ``repr`` picks the inner quoting
    (single or double) and ``json.dumps`` escapes it for the YAML
    double-quoted scalar, so the parsed value is ``repr(part)`` exactly.

    The parts are the running interpreter, never an external binary
    (claunch-ydx1e): ``printf`` and ``sh`` live in Git's ``usr/bin``, which
    the sweep process does not put on PATH, so the steps failed there with
    ``cannot execute 'printf': [WinError 2]``.
    """
    return ", ".join(json.dumps(repr(part)) for part in parts)


#: The child interpreter: ``sys.executable`` is whatever runs pytest, so the
#: step no longer depends on the host PATH. ``sys.stdout.write`` keeps the
#: output free of the trailing ``\r\n`` that ``print`` would add on Windows.
_PY = sys.executable
_HELLO = (_PY, "-c", "import sys; sys.stdout.write('hello')")

RUN = """
nodes:
  probe:
    prompt: probe
    effects: [process.run]
    do:
      - run:
          cmd: [%s]
          into: seen
          parse: line
        at: enter
body: {seq: [probe]}
""" % _cmd(*_HELLO)


def test_a_run_step_compiles_with_its_record():
    chart = _chart(RUN)
    node = chart.node("probe")
    entry = node.get("do")[0]
    assert entry["op"] == "run"
    assert entry["into"] == "seen"
    assert entry["parse"] == "line"
    assert entry["cmd"] == [repr(part) for part in _HELLO]


def test_a_run_step_needs_the_process_run_effect():
    body = RUN.replace("    effects: [process.run]\n", "")
    with pytest.raises(frontend.FrontendError, match="process.run"):
        _chart(body)


def test_select_needs_parse():
    body = RUN.replace("          parse: line\n",
                       "          select: {path: base.branch, default: \"'master'\"}\n")
    with pytest.raises(frontend.FrontendError, match="select needs parse"):
        _chart(body)


@pytest.mark.parametrize("into", ["inputs", "inputs.x", "a..b", "1abc", "a b"])
def test_into_must_be_a_data_path_beyond_inputs(into):
    body = RUN.replace("into: seen", f"into: {into}")
    with pytest.raises(frontend.FrontendError):
        _chart(body)


def test_allow_exit_takes_exit_codes():
    body = RUN.replace("          parse: line\n",
                       "          parse: line\n          allow_exit: [0, 'one']\n")
    with pytest.raises(frontend.FrontendError, match="allow_exit"):
        _chart(body)


def test_parse_must_be_json_or_line():
    body = RUN.replace("parse: line", "parse: yaml")
    with pytest.raises(frontend.FrontendError, match="parse"):
        _chart(body)


def test_a_successful_run_binds_the_record_and_journals_it(tmp_path):
    _start(tmp_path, RUN)
    state = _state(tmp_path)
    seen = state["data"]["seen"]
    assert seen["code"] == 0
    assert seen["stdout"] == "hello"
    assert seen["value"] == "hello"
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["into"] == "seen"
    assert events[0]["code"] == 0
    assert events[0]["node"] == "probe"


def test_allow_exit_makes_a_verdict_a_value(tmp_path):
    cmd = _cmd(_PY, "-c",
               "import sys; sys.stderr.write('nope\\n'); raise SystemExit(3)")
    body = """
    nodes:
      judge:
        prompt: judge
        effects: [process.run]
        do:
          - run:
              cmd: [%s]
              into: verdict
              allow_exit: [0, 3]
            at: enter
    body: {seq: [judge]}
    """ % cmd
    _start(tmp_path, body)
    state = _state(tmp_path)
    assert state["data"]["verdict"]["code"] == 3
    assert state["data"]["verdict"]["stdout"] == ""
    # the step succeeded: no failed result for it
    assert (state.get("result") or {}).get("judge", {}).get("outcome") != "fail"


def test_a_non_zero_exit_outside_allow_exit_fails_the_node(tmp_path):
    cmd = _cmd(_PY, "-c",
               "import sys; sys.stderr.write('boom\\n'); raise SystemExit(4)")
    body = """
    nodes:
      judge:
        prompt: judge
        effects: [process.run]
        do:
          - run:
              cmd: [%s]
              into: verdict
            at: enter
    body: {seq: [judge]}
    """ % cmd
    _start(tmp_path, body)
    state = _state(tmp_path)
    failed = state["result"]["judge"]
    assert failed["outcome"] == "fail"
    assert "exit 4" in failed["value"]["reason"]
    # the record is still there: a failure is readable afterwards, not lost
    assert state["data"]["verdict"]["code"] == 4
    assert state["data"]["verdict"]["stderr"].startswith("boom")


def test_a_parse_failure_fails_the_node_and_keeps_the_raw_output(tmp_path):
    cmd = _cmd(_PY, "-c", "import sys; sys.stdout.write('not json')")
    body = """
    nodes:
      judge:
        prompt: judge
        effects: [process.run]
        do:
          - run:
              cmd: [%s]
              into: verdict
              parse: json
            at: enter
    body: {seq: [judge]}
    """ % cmd
    _start(tmp_path, body)
    state = _state(tmp_path)
    failed = state["result"]["judge"]
    assert failed["outcome"] == "fail"
    assert "parse(json)" in failed["value"]["reason"]
    assert state["data"]["verdict"]["stdout"] == "not json"


def test_an_absent_select_path_fails_unless_a_default_is_given(tmp_path):
    cmd = _cmd(_PY, "-c", "import sys; sys.stdout.write('{}')")
    ok = """
    nodes:
      pick:
        prompt: pick
        effects: [process.run]
        do:
          - run:
              cmd: [%s]
              into: answer
              parse: json
              select: {path: base.branch, default: "'master'"}
            at: enter
    body: {seq: [pick]}
    """ % cmd
    _start(tmp_path, ok)
    state = _state(tmp_path)
    assert state["data"]["answer"]["selected"] == "master"

    bad = ok.replace(", default: \"'master'\"", "")
    start2 = tmp_path / "second"
    start2.mkdir()
    _start(start2, bad)
    state = _state(start2)
    failed = state["result"]["pick"]
    assert failed["outcome"] == "fail"
    assert "select" in failed["value"]["reason"]


def test_the_record_is_in_the_status_payload(tmp_path):
    _start(tmp_path, RUN)
    payload = runtime.status(cwd=str(tmp_path), scope="t")
    assert payload["data"]["seen"]["value"] == "hello"


def test_a_run_does_not_inherit_the_daemons_interpreter_setting(tmp_path, monkeypatch):
    # ``PYTHON_GIL=0`` is how a free-threading build turns the GIL off, and a
    # plain CPython refuses it during preinit -- before the child's code runs,
    # so a ``do: run`` step that inherited it died with no output at all and
    # the chain moved past it (claunch-q60zb: landing-target-now lost its
    # landing request that way). ``verify_env`` already takes the variable out
    # (claunch-v3d4i); this pins the same rule for the ``do: run`` seam.
    #
    # The child prints its own environment rather than a computed boolean, so
    # a failure shows what it actually received. Each argv item is a cflow2
    # expression, so a string constant is quoted twice: JSON quotes for the
    # YAML scalar, then the expression's own quotes inside it.
    printer = "import json,os;print(json.dumps(dict(os.environ)))"
    cmd = _cmd(_PY, "-c", printer)
    body = """
    nodes:
      show:
        prompt: show
        effects: [process.run]
        do:
          - run:
              cmd: [%s]
              into: seen
              parse: json
            at: enter
    body: {seq: [show]}
    """ % cmd
    monkeypatch.setenv("PYTHON_GIL", "0")
    _start(tmp_path, body)
    record = _state(tmp_path)["data"]["seen"]
    assert "value" in record, (
        "the do:run child produced no parsable JSON, so it never ran; "
        f"its record was {record}")
    child_env = record["value"]
    assert "PYTHON_GIL" not in child_env, (
        "the do:run child inherited the daemon's interpreter setting; "
        f"child environment was {sorted(child_env)}")


def test_existing_collection_ops_compile_and_run_unchanged(tmp_path):
    cols = """
    collections:
      prs:
        kind: queue
        key: number
        item: {number: int}
        access: {push: [driver], remove: [driver]}
    """
    body = """
    nodes:
      record:
        prompt: record
        do:
          - push: {to: prs, item: {number: 7}}
            at: enter
    body: {seq: [record]}
    """
    _start(tmp_path, body, cols)
    state = _state(tmp_path)
    assert [i["number"] for i in state["collections"]["prs"]["items"]] == [7]
    assert _events(tmp_path) == []


COLLECTIONS = """
collections:
  prs:
    kind: queue
    key: number
    item: {number: int}
    access: {push: [driver], remove: [driver]}
"""


def test_a_run_step_in_a_chart_with_collections_is_not_a_collection_address():
    """The checker resolves a collection address for push/set/remove/consume
    entries only. claunch-s6559 put ``run`` in the compiler and the runtime
    but left the collection pass addressing every entry, so a chart that
    declared any collection rejected its run entries as
    ``unknown-collection ... collection address None`` -- the canonical
    improv-worker-v2 hit it as soon as remote-setup bound the landing gates
    (claunch-s6559.1)."""
    errors = [str(f) for f in check.check(_chart(RUN, COLLECTIONS)) if f.level == "error"]
    assert errors == []


def test_a_run_step_inside_a_delegated_subtree_is_still_flagged():
    """Skipping the address pass must not swallow the delegation rule: a
    ``do:`` of any kind on a node strictly inside a non-inline subtree is an
    effect the delegating run never runs."""
    body = """
    nodes:
      inner:
        prompt: inner
        effects: [process.run]
        do:
          - run: {cmd: [%s], into: seen, parse: line}
            at: enter
    body:
      id: d
      executor: [subagent]
      seq: [inner]
    """ % _cmd(_PY, "-c", "pass")
    codes = [f.code for f in check.check(_chart(body, COLLECTIONS)) if f.level == "error"]
    assert codes.count("effect-in-delegation") == 1, codes
