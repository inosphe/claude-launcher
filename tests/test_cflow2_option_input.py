"""Option-level input declarations (claunch-9wghc): an ask or choose option
may declare ``input: required | optional`` (and ``input_label``). The run
refuses a required one with no text -- from a person too -- and every status
payload a card is drawn from carries the declaration."""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import asks, executors, frontend, runtime
from claude_launcher.daemon import flow_nudge, thread_gates, threads_api
from claude_launcher.threads import store as thread_store

T0 = 1_000_000.0
SCOPE = "w1"


@pytest.fixture(autouse=True)
def _no_dispatcher(monkeypatch):
    executors.register(None)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    yield
    executors.register(None)


def _compile(src):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


ASK = """
    nodes:
      gate:
        prompt: wait
        ask:
          prompt: "where?"
          options:
            here: {outcome: ok, description: stay}
            move: {outcome: moved, description: go, input: required,
                   input_label: "repository path"}
            note: {outcome: noted, input: optional}
      a: {prompt: a}
    body:
      try: [gate]
      catch: {moved: a, noted: a}
"""

CHOOSE = """
    nodes:
      a: {prompt: a}
      b: {prompt: b}
    body:
      id: pick
      choose:
        prompt: pick one
        chooser: user
        options:
          plain: {then: a}
          typed: {then: b, input: required, input_label: "why b"}
"""


def _kw(tmp_path):
    return {"cwd": str(tmp_path), "scope": SCOPE, "now": T0}


def _start(tmp_path, src):
    return runtime.start(_compile(src), cwd=str(tmp_path), scope=SCOPE, params=None,
                         caps={}, now=T0)


def test_the_declaration_compiles_onto_the_option():
    chart = _compile(ASK)
    opts = {o["name"]: o for o in chart.nodes["gate"].props["ask"]["options"]}
    assert opts["move"]["input"] == "required"
    assert opts["move"]["input_label"] == "repository path"
    assert opts["note"]["input"] == "optional" and "input_label" not in opts["note"]
    # an option that declares nothing compiles as it always did
    assert "input" not in opts["here"] and "input_label" not in opts["here"]


@pytest.mark.parametrize("body, match", [
    ("{input: always}", "input must be one of required, optional"),
    ("{input_label: x}", "input_label needs input"),
    ("{input: required, input_label: ''}", "input_label must be a non-empty string"),
])
def test_bad_declarations_are_refused(body, match):
    src = f"nodes:\n  a: {{prompt: a, ask: {{prompt: p, options: {{x: {body}, y: {{}}}}}}}}\nbody: a\n"
    with pytest.raises(frontend.FrontendError, match=match):
        _compile(src)
    choose = (f"nodes:\n  a: {{prompt: a}}\nbody:\n  choose:\n    chooser: user\n"
              f"    options:\n      x: {{then: a, {body[1:-1]}}}\n")
    with pytest.raises(frontend.FrontendError, match=match):
        _compile(choose)


def test_a_required_ask_option_is_refused_without_text_even_from_a_person(tmp_path):
    _start(tmp_path, ASK)
    st = runtime.status(**_kw(tmp_path))
    (a,) = st["asks"]
    opts = {o["name"]: o for o in a["options"]}
    assert opts["move"]["input"] == "required" and opts["move"]["input_label"] == "repository path"
    assert opts["note"] == {"name": "note", "description": "", "input": "optional"}
    assert opts["here"] == {"name": "here", "description": "stay"}
    for empty in (None, "", "   "):
        with pytest.raises(runtime.FlowError, match="needs input.*repository path"):
            asks.human_approve("gate", decision="move", reason=empty,
                               nudge_fn=lambda *a: None, **_kw(tmp_path))
    out = asks.human_approve("gate", decision="move", reason="~/works/x",
                             nudge_fn=lambda *a: None, **_kw(tmp_path))
    assert out["answered"]["decision"] == "move"


def test_an_optional_option_goes_without_text(tmp_path):
    _start(tmp_path, ASK)
    out = asks.human_approve("gate", decision="note", nudge_fn=lambda *a: None,
                             **_kw(tmp_path))
    assert out["answered"]["decision"] == "note"


def test_a_required_choose_option_is_refused_without_text(tmp_path):
    _start(tmp_path, CHOOSE)
    st = runtime.status(**_kw(tmp_path))
    (c,) = st["choices"]
    opts = {o["name"]: o for o in c["options"]}
    assert opts["typed"]["input"] == "required" and "input" not in opts["plain"]
    with pytest.raises(runtime.FlowError, match="needs input.*why b"):
        runtime.select("pick", "typed", "", caller=runtime.CALLER_USER, **_kw(tmp_path))
    out = runtime.select("pick", "typed", "because", caller=runtime.CALLER_USER,
                         **_kw(tmp_path))
    assert [t["label"] for t in out["tasks"]] == ["b"]


def test_the_gate_surfaces_carry_the_declaration(tmp_path):
    _start(tmp_path, ASK)
    gate = thread_gates.resolve(SCOPE, "gate", cwd=str(tmp_path))
    move = next(o for o in gate["options"] if o["name"] == "move")
    assert move["input"] == "required" and move["input_label"] == "repository path"
    presses = flow_nudge.v2_presses({"cwd": str(tmp_path), "scope": SCOPE},
                                    {"kind": "ask", "instance": "gate@1",
                                     "options": gate["options"]})
    by = {p["label"]: p for p in presses}
    assert by["move"]["reason_required"] is True
    assert by["move"]["input_label"] == "repository path"
    assert by["note"].get("reason_optional") is True and "reason_required" not in by["note"]
    assert "reason_required" not in by["here"] and "reason_optional" not in by["here"]


def test_a_thread_card_press_on_a_required_option_needs_the_note():
    data = {"type": "choice", "choices": ["here", "move"],
            "gate": {"options": [{"name": "here"},
                                 {"name": "move", "input": "required",
                                  "input_label": "repository path"}]}}
    with pytest.raises(thread_store.ThreadError, match="needs text.*repository path"):
        threads_api._gate_answer_check(data, "move", "  ")
    threads_api._gate_answer_check(data, "move", "/repo")
    threads_api._gate_answer_check(data, "here", None)
