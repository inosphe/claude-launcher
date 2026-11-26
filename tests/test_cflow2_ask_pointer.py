"""A routed ask's text is sent to a responder once (claunch-trh9f.8).

Before: the responder got the question's prompt three times -- (a) in the
mesh ``decide`` message, (b) in ``flow_asks``, (c) echoed back in the
``flow_answer`` receipt. Now (c) carries no prompt, and (a) carries a pointer
to (b) instead of the text -- unless a session asked cannot read by id (its
harness does not declare ``mcp.claunch``, or cannot be read), in which case
the message still carries the text.
"""

from __future__ import annotations

import json
import re
import sqlite3
import textwrap

import pytest

from claude_launcher import daemon_client
from claude_launcher.cflow import responders
from claude_launcher.cflow2 import asks, executors, frontend, runtime

T0 = 1_000_000.0
SCOPE = "w1"
PROMPT = "ship it? read the diff at 3fc44afd before you answer"

CHART = f"""
    nodes:
      review:
        prompt: wait
        ask:
          prompt: "{PROMPT}"
          from: [{{role: leader, scope: sibling}}]
          otherwise: human
          timeout: 60
          options:
            request: {{outcome: ok, description: queue it}}
            hold: {{outcome: hold, description: freeze}}
        returns: {{ok: {{}}, hold: {{}}}}
    body:
      - id: landing
        choose:
          chooser: agent
          prompt: land?
          options:
            request: {{then: []}}
            escalate: {{then: [review]}}
"""


@pytest.fixture(autouse=True)
def _no_dispatcher(monkeypatch):
    executors.register(None)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    yield
    executors.register(None)


def _pool():
    lead = responders.Responder(session="s-lead", handle="lead", role="leader",
                                local=True, reachability="idle")
    return lambda **_: responders.Pool(mesh="m", me=SCOPE, members={"lead": lead},
                                       reachable={"lead"}, ancestors=[], siblings={"lead"})


def _routed(tmp_path, monkeypatch, harness):
    """Open the ask under a choice with a reason, route it to s-lead whose
    harness is ``harness``, and return (rec, kw, posted bodies)."""
    monkeypatch.setattr(asks, "HARNESS_FN", lambda s: harness if s == "s-lead" else "")
    posted = []

    class Client:
        def post(self, path, body, timeout=None):
            posted.append(body)
            return {}

    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda: (Client(), None))
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(CHART))
    kw = {"cwd": str(tmp_path), "scope": SCOPE, "now": T0}
    runtime.start(chart, cwd=kw["cwd"], scope=SCOPE, caps={}, now=T0)
    runtime.select("landing", "escalate", "delta 0: already landed as 3fc44afd", **kw)
    asks.route(cwd=kw["cwd"], scope=SCOPE, now=T0, pool_fn=_pool())
    rec = next(iter(runtime.status(**kw)["asks"]))
    return rec, kw, posted


def test_the_decide_message_points_to_flow_asks_instead_of_the_text(tmp_path, monkeypatch):
    rec, kw, posted = _routed(tmp_path, monkeypatch, "claude")
    (msg,) = posted
    assert msg["type"] == "decide" and msg["ref"]["id"] == rec["ask"]
    body = msg["body"]
    assert PROMPT not in body
    # what stays: who asks about which task, the id, where the text is, why,
    # the answers and the answer tool
    assert "needs a decision on cflow2 workflow 't', task 'review'" in body
    assert f"Question {rec['ask']!r}" in body and "'flow_asks' tool" in body
    assert "Why this question is open: at 'landing'" in body and "delta 0" in body
    assert "  - request: queue it" in body and "  - abstain:" in body
    assert "'flow_answer' tool" in body
    # flow_asks is where the text is read, once
    (listed,) = asks.pending_for("s-lead")
    assert listed["prompt"] == PROMPT


def test_a_responder_whose_mcp_is_down_still_has_a_way_to_the_text(tmp_path, monkeypatch):
    """A harness that declares mcp.claunch may still have no live MCP process
    (it did not start, or it runs old code). The pointer then names the CLI
    read of the same record, and that read does carry the text."""
    rec, kw, posted = _routed(tmp_path, monkeypatch, "claude")
    body = posted[0]["body"]
    # the slot as the run stores it (the scope is normalized: "w1" -> "w1@main")
    m = re.search(r"'claunch cflow2 status --scope (\S+) --json' in (\S+) ", body)
    assert m and m.group(2) == kw["cwd"]
    st = runtime.status(cwd=m.group(2), scope=m.group(1), now=T0)
    assert [a["prompt"] for a in st["asks"] if a["ask"] == rec["ask"]] == [PROMPT]


@pytest.mark.parametrize("harness", ["pi", "kimi", ""])
def test_a_responder_that_cannot_read_by_id_gets_the_text(tmp_path, monkeypatch, harness):
    """pi has no MCP client; kimi declares no mcp.claunch; "" is a session the
    registry cannot tell about. Each still gets the question in the message."""
    _, _, posted = _routed(tmp_path, monkeypatch, harness)
    body = posted[0]["body"]
    assert PROMPT in body
    assert "'flow_asks' tool (its 'prompt' field)" not in body


def test_flow_answer_does_not_send_the_prompt_back(tmp_path, monkeypatch):
    rec, kw, _ = _routed(tmp_path, monkeypatch, "claude")
    receipt = asks.answer_by_id(rec["ask"], "request", "diff is clean", by_session="s-lead",
                                now=T0, nudge_fn=lambda *a: None)
    assert "prompt" not in receipt
    assert receipt["ask"] == rec["ask"] and receipt["decision"] == "request"
    assert receipt["reason"] == "diff is clean" and receipt["task"] == "review"


def test_reads_by_id_follows_the_harness_capability():
    def of(name):
        return lambda s: name

    assert asks.reads_by_id("x", harness_fn=of("claude")) is True
    assert asks.reads_by_id("x", harness_fn=of("codex")) is True
    assert asks.reads_by_id("x", harness_fn=of("pi")) is False
    assert asks.reads_by_id("x", harness_fn=of("devin")) is False
    assert asks.reads_by_id("x", harness_fn=of("")) is False
    assert asks.reads_by_id("x", harness_fn=of("no-such-harness")) is False


def test_carries_prompt_needs_every_session_asked_to_read_by_id():
    harness = {"a": "claude", "b": "pi"}.get
    fn = lambda s: harness(s) or ""  # noqa: E731
    one = {"asked": [{"session": "a"}]}
    both = {"asked": [{"session": "a"}, {"session": "b"}]}
    assert asks.carries_prompt(one, harness_fn=fn) is False
    assert asks.carries_prompt(both, harness_fn=fn) is True
    assert asks.carries_prompt({"asked": []}, harness_fn=fn) is True
    assert asks.carries_prompt({"asked": [{"handle": "h"}]}, harness_fn=fn) is True


def test_the_harness_is_read_from_this_daemons_session_registry():
    from claude_launcher.daemon import paths

    db = paths.sessions_db()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (name TEXT PRIMARY KEY, data TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO sessions VALUES (?, ?, '')",
                 ("s-pi", json.dumps({"def": {"name": "s-pi", "harness": "pi"}})))
    conn.execute("INSERT INTO sessions VALUES (?, ?, '')",
                 ("s-bad", "not json"))
    conn.commit()
    conn.close()
    assert asks.default_harness_of("s-pi") == "pi"
    assert asks.default_harness_of("s-bad") == ""
    assert asks.default_harness_of("s-none") == ""
    assert asks.default_harness_of("") == ""


PARENT_CHART = f"""
    nodes:
      accept:
        prompt: wait
        ask:
          prompt: "{PROMPT}"
          from: [{{role: parent}}]
          otherwise: human
          timeout: 60
          options:
            accept: {{outcome: ok, description: go}}
            revise: {{outcome: revise, description: rework the plan}}
        returns: {{ok: {{}}, revise: {{}}}}
    body: [accept]
"""


def _typed_to_parent(tmp_path, monkeypatch, harness):
    """Open a ``from: parent`` ask, whose question is typed into the parent's
    terminal (asks.route's direct path), and return what was typed."""
    monkeypatch.setattr(asks, "HARNESS_FN", lambda s: harness if s == "boss" else "")
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(PARENT_CHART))
    runtime.start(chart, cwd=str(tmp_path), scope=SCOPE, caps={}, now=T0,
                  driver=SCOPE, driver_parent="boss")
    typed = []
    asks.route(cwd=str(tmp_path), scope=SCOPE, now=T0,
               pool_fn=lambda **_: responders.Pool(mesh="m", me=SCOPE, members={},
                                                   reachable=set(), ancestors=[],
                                                   siblings=set()),
               deliver_fn=lambda rec, ctx: pytest.fail("a parent ask went to the mesh"),
               nudge_fn=lambda session, text, cwd=None: typed.append((session, text)) or [session])
    (rec,) = runtime.status(cwd=str(tmp_path), scope=SCOPE, now=T0)["asks"]
    return rec, typed


def test_the_question_typed_into_the_parent_points_to_flow_asks(tmp_path, monkeypatch):
    rec, typed = _typed_to_parent(tmp_path, monkeypatch, "claude")
    ((session, text),) = typed
    assert session == "boss"
    assert PROMPT not in text
    assert f"Question {rec['ask']!r}" in text and "'flow_asks' tool" in text
    assert "  - accept: go" in text and "'flow_answer' tool" in text
    (listed,) = asks.pending_for("boss")
    assert listed["prompt"] == PROMPT


def test_a_parent_that_cannot_read_by_id_is_typed_the_text(tmp_path, monkeypatch):
    _, typed = _typed_to_parent(tmp_path, monkeypatch, "pi")
    ((_, text),) = typed
    assert PROMPT in text
    assert "'flow_asks' tool (its 'prompt' field)" not in text
