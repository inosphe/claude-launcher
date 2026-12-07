"""A person's gate says when its window closes (claunch-pgsuo.1).

The five-minute window a card promises is not the gate's own: ``choose``
has no clock for a person, and an ask's ``deadline`` is the routing group's
and is cleared the moment it falls to a person (``_ask_fall``). The clock
belongs to the enclosing ``timeout`` node, whose ``frame["deadline"]`` only
the runtime's time transition ever read -- so a gate about to vanish read
as one that waits forever (claunch-pgsuo).

``closes_at`` carries that value out on all three surfaces the issue names:
``runtime.status`` (asks and choices), the daemon's rail answer (and with
it ``gates.db``'s card and ``/api/gates``), and the work board's gate row.
It is a *different* field from ``deadline`` on purpose: one is when the
responder group gives up, the other is when the window shuts.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import executors, frontend, runtime

T0 = 1_000_000.0
SCOPE = "w1"


@pytest.fixture(autouse=True)
def _no_dispatcher(monkeypatch):
    executors.register(None)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    yield
    executors.register(None)


def _start(tmp_path, src, scope=SCOPE, now=T0):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    cwd = str(tmp_path)
    kw = {"cwd": cwd, "scope": scope, "now": now}
    runtime.start(chart, cwd=cwd, scope=scope, caps={}, now=now)
    return kw


def _iso(ts):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# ── the runtime payload ────────────────────────────────────────────────────

ASK_IN_WINDOW = """
nodes:
  gate:
    prompt: wait
    ask: {prompt: "close it?", otherwise: human}
body:
  timeout:
    seconds: 300
    do: [gate]
    else: []
"""


def test_an_ask_under_a_timeout_carries_when_the_window_closes(tmp_path):
    """The ask that opened the issue: a person's gate inside a 300-second
    ``timeout``. ``deadline`` is absent (no routing group ever held it), so
    before this the card had no time of any kind."""
    kw = _start(tmp_path, ASK_IN_WINDOW)
    st = runtime.status(**kw)
    (a,) = st["asks"]
    assert a["deadline"] is None           # no routing deadline exists here
    assert a["closes_at"] == _iso(T0 + 300)


def test_a_choice_under_a_timeout_carries_the_same_value(tmp_path):
    """``choose`` is the other person gate, and ``improv-leader-v2``'s
    ``ahead-approval-deadline`` is exactly this shape (300 seconds around a
    ``chooser: [user, parent]`` choice)."""
    kw = _start(tmp_path, """
        body:
          timeout:
            seconds: 300
            do:
              - id: pick
                choose:
                  prompt: drain or continue?
                  chooser: user
                  options:
                    drain: {then: []}
                    keep: {then: []}
            else: []
        """)
    (c,) = runtime.status(**kw)["choices"]
    assert "deadline" not in c
    assert c["closes_at"] == _iso(T0 + 300)


def test_the_earliest_enclosing_window_wins(tmp_path):
    """Nested timeouts: the inner one is entered later and can expire after
    the outer, so the value that actually closes the gate is the minimum."""
    kw = _start(tmp_path, """
        nodes:
          gate:
            prompt: wait
            ask: {prompt: "close it?", otherwise: human}
        body:
          timeout:
            seconds: 600
            do:
              - timeout:
                  seconds: 100
                  do: [gate]
                  else: []
            else: []
        """)
    (a,) = runtime.status(**kw)["asks"]
    assert a["closes_at"] == _iso(T0 + 100)


def test_a_gate_with_no_enclosing_timeout_leaves_the_key_out(tmp_path):
    """Old payloads must stay byte-identical for runs that have no window:
    the key is absent, not ``None``."""
    kw = _start(tmp_path, """
        nodes:
          gate:
            prompt: wait
            ask: {prompt: "close it?", otherwise: human}
        body: [gate]
        """)
    (a,) = runtime.status(**kw)["asks"]
    assert "closes_at" not in a

    kw = _start(tmp_path / "b", """
        body:
          - id: pick
            choose:
              prompt: which?
              chooser: user
              options: {one: {then: []}}
        """, scope="w2")
    (c,) = runtime.status(**kw)["choices"]
    assert "closes_at" not in c


def test_a_timeout_already_in_else_no_longer_bounds_the_gate(tmp_path):
    """Once the window has fired the body is cancelled, so a node in ``else``
    is no longer a bound. Walking the saved instance document directly keeps
    this honest without inventing a run shape the engine cannot reach."""
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent("""
        nodes:
          gate: {prompt: wait, ask: {prompt: "close it?", otherwise: human}}
        body:
          timeout: {seconds: 300, do: [gate], else: []}
        """))
    window_node = next(n.id for n in chart.nodes.values() if n.type == "timeout")
    inst = {
        "gate@2": {"id": "gate@2", "node": "gate", "parent": "window@1"},
        "window@1": {"id": "window@1", "node": window_node, "parent": None,
                     "frame": {"phase": "else", "deadline": T0 + 300}},
    }
    assert runtime.enclosing_deadline(inst, chart, "gate@2") is None

    inst["window@1"]["frame"]["phase"] = "body"
    assert runtime.enclosing_deadline(inst, chart, "gate@2") == T0 + 300


# ── the daemon's rail answer and the card it becomes ──────────────────────


def test_the_rail_answer_carries_closes_at_as_epoch_seconds(tmp_path):
    """``_rail_answers`` writes the card, and ``gate_registry`` stores that
    dict verbatim, so this one field reaches ``gates.db`` and ``/api/gates``
    without another hop. Read through the real ``rail_entries`` against a
    real run, the way the existing rail tests do."""
    from claude_launcher.daemon import cflow2_web

    cwd = str(tmp_path)
    _start(tmp_path, ASK_IN_WINDOW, scope="s1")
    r = cflow2_web.rail_entries([("s1", cwd)])["s1"]
    answers = [a for a in r["answers"] if a["kind"] == "ask"]
    (entry,) = answers
    assert entry["closes_at"] == T0 + 300
    assert entry["opened_at"] == T0


def test_a_rail_answer_without_a_window_has_no_closes_at_key(tmp_path):
    """A run with no enclosing timeout leaves the key out, so a card reader
    written before this change sees the payload it always saw."""
    from claude_launcher.daemon import cflow2_web

    cwd = str(tmp_path)
    _start(tmp_path, """
        nodes:
          gate:
            prompt: wait
            ask: {prompt: "close it?", otherwise: human}
        body: [gate]
        """, scope="s1")
    r = cflow2_web.rail_entries([("s1", cwd)])["s1"]
    answers = [a for a in r["answers"] if a["kind"] == "ask"]
    (entry,) = answers
    assert "closes_at" not in entry
    assert entry["opened_at"] == T0


# ── the work board ────────────────────────────────────────────────────────


def test_a_gate_row_carries_closes_at_onto_the_work_board():
    """The work board (daemon/workboard.py) shows when a person's gate
    closes; it reads the registry card's ``closes_at`` (claunch-29dda)."""
    from claude_launcher.daemon import workboard

    closes = T0 + 300
    (d,) = workboard.gate_decisions([{
        "key": "w1:r1:ask:ask2-x", "session": "w1", "kind": "ask", "cwd": "/w",
        "scope": "w1@main", "item": "ask2-x", "opened_at": T0,
        "card": {"instance": "gate@2", "label": "gate", "closes_at": closes}}])
    assert d["closes_at"] == closes
    assert d["opened_at"] == T0


def test_a_gate_row_without_closes_at_has_none_on_the_work_board():
    from claude_launcher.daemon import workboard

    (d,) = workboard.gate_decisions([{
        "key": "w1:r1:ask:ask2-y", "session": "w1", "kind": "ask", "cwd": "/w",
        "scope": "w1@main", "item": "ask2-y", "opened_at": T0,
        "card": {"instance": "gate@3", "label": "gate"}}])
    assert d["closes_at"] is None
