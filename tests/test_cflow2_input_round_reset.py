"""Start inputs tied to the run's course: ``round_reset`` and ``lock``
(claunch-5h24e.1, docs/cflow-v2.md 2.6).

``round_reset: <value>`` writes the value into the input when a ``rounds:
true`` loop starts its second or later iteration -- unless a person wrote
the input during the round that just ended. ``lock: {by, in, value}`` holds
an input at ``value`` and read-only while input ``by`` holds one of ``in``.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import frontend, inputs, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

DEF = """
inputs:
  mode: {type: enum, choices: [auto, work, investigation], default: auto,
         set_by: [user], round_reset: auto}
  approve:
    type: bool
    default: true
    set_by: [user]
    lock: {by: mode, in: [investigation], value: false}
nodes:
  a: {title: Step A, prompt: "do a mode=${data.inputs.mode} approve=${data.inputs.approve}"}
body:
  loop: {while: "true", max: 5, do: a, rounds: true}
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _chart(text: str = DEF):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(text))


def _start(tmp_path, values=None):
    return runtime.start(_chart(), cwd=str(tmp_path), scope="t", caps={}, driver="drv",
                         inputs=values or {}, now=T0)


def _person(tmp_path, name, value):
    return runtime.set_input(name, value, caller=runtime.CALLER_USER, cwd=str(tmp_path),
                             scope="t", now=T0)


def _round(tmp_path):
    return runtime.report("a", cwd=str(tmp_path), scope="t", now=T0)


def _values(tmp_path):
    return RunStore(str(tmp_path), "t").load_state()["data"]["inputs"]


def _sets(tmp_path):
    return [(e["name"], e["value"], e["by"]) for e in RunStore(str(tmp_path), "t").journal()
            if e["event"] == "input_set"]


# -- declaration -------------------------------------------------------------
def test_schema_keeps_round_reset_and_lock():
    decl = inputs.schema({"m": {"type": "enum", "choices": ["a", "b"], "round_reset": "a"},
                          "x": {"type": "bool", "lock": {"by": "m", "in": ["b"],
                                                         "value": False}}})
    assert decl["m"]["round_reset"] == "a" and decl["m"]["lock"] is None
    assert decl["x"]["lock"] == {"by": "m", "in": ["b"], "value": False}
    assert decl["x"]["round_reset"] is None
    view = {v["name"]: v for v in inputs.view(decl)}
    assert view["x"]["lock"]["by"] == "m"


@pytest.mark.parametrize("raw, msg", [
    ({"m": {"type": "enum", "choices": ["a"], "round_reset": "z"}}, "round_reset 'z'"),
    ({"m": {"type": "invariants", "round_reset": []}}, "round_reset does not apply"),
    ({"x": {"type": "bool", "lock": {"by": "nope", "in": [1], "value": False}}},
     "lock.by must name a declared input"),
    ({"x": {"type": "bool", "lock": {"by": "x", "in": [True], "value": False}}},
     "names the input itself"),
    ({"m": {"type": "enum", "choices": ["a"]},
      "x": {"type": "bool", "lock": {"by": "m", "in": ["q"], "value": False}}},
     "lock.in value 'q'"),
    ({"m": {"type": "enum", "choices": ["a"]},
      "x": {"type": "bool", "lock": {"by": "m", "in": ["a"]}}}, "needs the value"),
    ({"m": {"type": "enum", "choices": ["a"]},
      "x": {"type": "bool", "lock": {"by": "m", "in": ["a"], "value": "maybe"}}},
     "lock.value"),
    ({"m": {"type": "enum", "choices": ["a"]},
      "x": {"type": "bool", "lock": {"by": "m", "in": ["a"], "value": False, "z": 1}}},
     "unknown lock key"),
    ({"m": {"type": "bool"},
      "x": {"type": "bool", "lock": {"by": "m", "in": [True], "value": False}},
      "y": {"type": "bool", "lock": {"by": "x", "in": [True], "value": False}}},
     "locked itself"),
])
def test_bad_declarations_are_refused(raw, msg):
    with pytest.raises(inputs.InputsError, match=msg):
        inputs.schema(raw)


# -- lock ----------------------------------------------------------------------
def test_normalize_forces_a_locked_input():
    decl = _chart().meta["inputs"]
    values, errors = inputs.normalize(decl, {"mode": "investigation", "approve": True})
    assert errors == {} and values["approve"] is False
    values, _ = inputs.normalize(decl, {"mode": "work"})
    assert values["approve"] is True


def test_a_start_in_investigation_holds_approval_false(tmp_path):
    out = _start(tmp_path, {"mode": "investigation", "approve": "true"})
    assert out["inputs"]["approve"] is False


def test_a_locked_input_is_read_only(tmp_path):
    _start(tmp_path, {"mode": "investigation"})
    with pytest.raises(runtime.FlowError, match="read-only while mode is investigation"):
        _person(tmp_path, "approve", "true")


def test_writing_the_by_input_writes_the_locked_one(tmp_path):
    _start(tmp_path, {"mode": "work"})
    assert _values(tmp_path)["approve"] is True
    _person(tmp_path, "mode", "investigation")
    assert _values(tmp_path)["approve"] is False
    assert _sets(tmp_path) == [("mode", "investigation", "user"),
                               ("approve", False, "lock")]
    # leaving the lock keeps the held value until somebody changes it
    _person(tmp_path, "mode", "work")
    assert _values(tmp_path)["approve"] is False
    _person(tmp_path, "approve", "true")
    assert _values(tmp_path)["approve"] is True


# -- round_reset ---------------------------------------------------------------
def test_round_two_resets_to_auto(tmp_path):
    _start(tmp_path, {"mode": "investigation"})
    assert _values(tmp_path) == {"mode": "investigation", "approve": False}
    out = _round(tmp_path)
    assert out["tasks"][0]["prompt"].startswith("do a mode=auto")
    assert _values(tmp_path)["mode"] == "auto"
    # the lock released; approval keeps the held value
    assert _values(tmp_path)["approve"] is False
    assert ("mode", "auto", runtime.BY_ROUND_RESET) in _sets(tmp_path)


def test_round_one_is_not_reset(tmp_path):
    out = _start(tmp_path, {"mode": "work"})
    assert out["tasks"][0]["prompt"].startswith("do a mode=work")
    assert _sets(tmp_path) == []


def test_a_persons_write_during_a_round_carries_to_the_next(tmp_path):
    _start(tmp_path, {"mode": "work"})
    _person(tmp_path, "mode", "investigation")      # during round 1, for round 2
    _round(tmp_path)                                 # round 2 starts
    assert _values(tmp_path)["mode"] == "investigation"
    _round(tmp_path)                                 # round 3: nobody wrote in round 2
    assert _values(tmp_path)["mode"] == "auto"


def test_a_definition_without_round_reset_writes_nothing(tmp_path):
    text = DEF.replace(", round_reset: auto", "")
    runtime.start(_chart(text), cwd=str(tmp_path), scope="t", caps={}, driver="drv",
                  inputs={"mode": "work"}, now=T0)
    _round(tmp_path)
    assert _values(tmp_path)["mode"] == "work"
    assert _sets(tmp_path) == []
