"""An ask's deadline care: a reminder before the deadline and a responder's
request for more time (claunch-yfgz4).

The rule under test. An ``ask`` with a ``timeout`` may declare
``remind_before: N`` -- once fewer than N seconds of a routed responder's
deadline remain, the responders that have neither answered nor abstained get
one reminder (``ask_reminded``, a mesh ``say``) -- and ``extend: {max,
seconds}`` -- a responder may ask for more time with a reason
(``flow_ask_extend``): each request adds at most ``seconds``, a responder gets
``max`` of them, and inside those bounds it is granted without anyone's
approval (``ask_extended``). Both are counted per routing, like the timeout
they act on. An ask that declares neither behaves exactly as before.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow import responders
from claude_launcher.cflow2 import asks, frontend, runtime

T0 = 1_000_000.0
SCOPE = "w1"

CARED = """
nodes:
  a:
    prompt: a
    ask:
      prompt: "pass or changes?"
      from: [{role: reviewer}]
      otherwise: human
      timeout: 900
      remind_before: 300
      extend: {max: 2, seconds: 600}
      options:
        pass: {description: ship it}
        changes: {description: fix it}
  b: {prompt: b}
body: [a, b]
"""

# The same ask with no deadline care: nothing new happens.
PLAIN = CARED.replace("      remind_before: 300\n", "").replace(
    "      extend: {max: 2, seconds: 600}\n", "")

# Two reviewers in one group: either may be the one asked.
TWO = {"rev": "reviewer", "rev2": "reviewer"}


def _compile(src):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


def _member(handle, role):
    return responders.Responder(session=f"s-{handle}", handle=handle, role=role,
                                local=True, reachability="idle")


def _pool(members=None):
    members = members or {"rev": "reviewer"}
    base = dict(mesh="m", me="w1",
                members={h: _member(h, r) for h, r in members.items()},
                reachable=set(members), ancestors=[], siblings=set())
    return lambda **_: responders.Pool(**base)


class Drv:
    def __init__(self, tmp_path, monkeypatch, src=CARED):
        self.cwd = str(tmp_path / "repo")
        (tmp_path / "repo").mkdir()
        runtime.start(_compile(src), cwd=self.cwd, scope=SCOPE, caps={}, now=T0,
                      driver="w1", mesh="m")
        self.reminded = []
        monkeypatch.setattr(runtime, "REMIND_FN",
                            lambda item, sender: self.reminded.append((item, sender)))
        monkeypatch.setattr(runtime, "WITHDRAW_FN", lambda item, sender: None)

    def kw(self, now=T0):
        return {"cwd": self.cwd, "scope": SCOPE, "now": now}

    def route(self, members=None, now=T0):
        asks.route(pool_fn=_pool(members), deliver_fn=lambda rec, ctx: None,
                   nudge_fn=lambda *a, **k: [], **self.kw(now))

    def tick(self, now):
        # the daemon clock's door: it saves every pass (status saves only a move)
        return runtime.wait_tick(now=now, cwd=self.cwd, scope=SCOPE)

    def ask(self, now=T0):
        return runtime.status(tick=False, **self.kw(now))["asks"][0]

    def rec(self):
        st = runtime.RunStore(self.cwd, SCOPE)
        return next(iter(st.load_state()["asks"].values()))

    def events(self, kind):
        return [e for e in runtime.journal(cwd=self.cwd, scope=SCOPE)
                if e.get("event") == kind]


# -- the declaration -----------------------------------------------------------


def _ask_of(chart):
    return [n for n in chart.nodes.values() if isinstance(n.get("ask"), dict)
            and n.get("ask")][0].get("ask")


def test_the_deadline_care_compiles():
    a = _ask_of(_compile(CARED))
    assert a["remind_before"] == 300.0
    assert a["extend"] == {"max": 2, "seconds": 600.0}


def test_an_undeclared_ask_carries_no_deadline_care():
    a = _ask_of(_compile(PLAIN))
    assert "remind_before" not in a and "extend" not in a


@pytest.mark.parametrize("edit, says", [
    (("      remind_before: 300\n", "      remind_before: 900\n"), "must be below"),
    (("      timeout: 900\n", ""), "needs a literal ask.timeout"),
    (("{max: 2, seconds: 600}", "{max: 0, seconds: 600}"), "whole number above 0"),
    (("{max: 2, seconds: 600}", "{max: 2}"), "needs 'seconds'"),
    (("{max: 2, seconds: 600}", "{max: 2, seconds: 600, by: user}"), "by"),
])
def test_a_bad_declaration_is_refused(edit, says):
    with pytest.raises(Exception) as exc:
        _compile(CARED.replace(*edit))
    assert says in str(exc.value)


def test_the_canonical_peer_review_declares_it():
    from pathlib import Path

    import claude_launcher

    path = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"
    chart = frontend.compile_file(path)
    a = chart.node("round/land/peer-review").get("ask")
    assert (a["timeout"], a["remind_before"], a["extend"]) == \
        (900.0, 300.0, {"max": 2, "seconds": 600.0})


# -- the reminder --------------------------------------------------------------


def test_one_reminder_goes_out_once_under_300s_left(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    assert d.ask()["asked"] == ["rev"]
    d.tick(T0 + 599)  # 301s left: not yet
    assert d.reminded == [] and d.events("ask_reminded") == []
    d.tick(T0 + 601)  # 299s left
    assert len(d.reminded) == 1
    item, sender = d.reminded[0]
    assert sender == "w1"
    assert [e["handle"] for e in item["pending"]] == ["rev"]
    assert item["ask"] == d.rec()["id"] and item["mesh"] == "m"
    assert 298 <= item["remaining"] <= 299
    text = asks.reminder_text(item, sender=sender)
    assert item["ask"] in text and "flow_answer" in text and "flow_ask_extend" in text
    assert "299s" in text
    # later ticks before the deadline do not repeat it
    d.tick(T0 + 700)
    d.tick(T0 + 899)
    assert len(d.reminded) == 1
    ev = d.events("ask_reminded")
    assert len(ev) == 1 and ev[0]["to"] == ["rev"]


def test_a_reminder_wakes_nobody_else(tmp_path, monkeypatch):
    """A reminder is a notice: it does not count as a move of the run."""
    d = Drv(tmp_path, monkeypatch)
    d.route()
    assert runtime.wait_tick(now=T0 + 601, cwd=d.cwd, scope=SCOPE)["ticked"] == 0
    assert len(d.reminded) == 1


def test_a_responder_who_answered_is_not_reminded(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    runtime.answer(d.rec()["id"], "pass", "read it", by_session="s-rev", **d.kw(T0 + 100))
    d.tick(T0 + 601)
    assert d.reminded == [] and d.events("ask_reminded") == []


def test_a_responder_who_abstained_is_not_reminded(tmp_path, monkeypatch):
    """Two reviewers asked together: the one who abstained is left out."""
    src = CARED.replace("from: [{role: reviewer}]", "from: [{role: leader}]")
    d = Drv(tmp_path, monkeypatch, src=src)
    d.route(members={"l1": "leader", "l2": "leader"})
    assert sorted(d.ask()["asked"]) == ["l1", "l2"]
    runtime.answer(d.rec()["id"], "abstain", "no basis", by_session="s-l1",
                   **d.kw(T0 + 100))
    d.tick(T0 + 601)
    assert len(d.reminded) == 1
    assert [e["handle"] for e in d.reminded[0][0]["pending"]] == ["l2"]


def test_the_next_reviewer_gets_its_own_reminder(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route(members=TWO)
    first = d.ask()["asked"][0]
    d.tick(T0 + 601)
    d.tick(T0 + 901)  # first reviewer's deadline: the next member of the group
    d.route(members=TWO, now=T0 + 901)
    second = d.ask(T0 + 901)["asked"][0]
    assert second != first
    d.tick(T0 + 901 + 601)
    assert [it["pending"][0]["handle"] for it, _ in d.reminded] == [first, second]


def test_an_undeclared_ask_sends_no_reminder(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch, src=PLAIN)
    d.route()
    d.tick(T0 + 601)
    d.tick(T0 + 899)
    assert d.reminded == [] and d.events("ask_reminded") == []
    d.tick(T0 + 901)
    assert d.events("ask_timeout")  # the timeout itself is unchanged


# -- the extension -------------------------------------------------------------


def test_an_extension_pushes_the_deadline_and_is_journaled(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    aid = d.rec()["id"]
    before = d.rec()["deadline"]
    out = runtime.extend_ask(aid, "still running the harness", by_session="s-rev",
                             **d.kw(T0 + 650))
    assert out["seconds"] == 600.0 and out["extensions_used"] == 1
    assert d.rec()["deadline"] == before + 600
    ev = d.events("ask_extended")
    assert len(ev) == 1
    assert ev[0]["reason"] == "still running the harness"
    assert ev[0]["by"] == "rev" and ev[0]["by_session"] == "s-rev"
    assert ev[0]["count"] == 1 and ev[0]["max"] == 2
    # the old deadline passes without moving the question
    d.tick(T0 + 901)
    assert d.ask(T0 + 901)["resolution"] == "asked" and d.events("ask_timeout") == []
    # ... and the new one gets its own reminder
    d.tick(T0 + 1500 - 299)
    assert d.events("ask_timeout") == []


def test_an_extension_rearms_the_reminder(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    d.tick(T0 + 601)
    assert len(d.reminded) == 1
    runtime.extend_ask(d.rec()["id"], "need longer", by_session="s-rev", **d.kw(T0 + 610))
    d.tick(T0 + 700)  # 800s left on the new deadline
    assert len(d.reminded) == 1
    d.tick(T0 + 1201)  # 299s left
    assert len(d.reminded) == 2


def test_a_smaller_extension_may_be_asked(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    before = d.rec()["deadline"]
    runtime.extend_ask(d.rec()["id"], "a few minutes", 120, by_session="s-rev", **d.kw())
    assert d.rec()["deadline"] == before + 120


def test_past_the_limit_an_extension_is_refused(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    aid = d.rec()["id"]
    runtime.extend_ask(aid, "one", by_session="s-rev", **d.kw())
    runtime.extend_ask(aid, "two", by_session="s-rev", **d.kw())
    deadline = d.rec()["deadline"]
    with pytest.raises(runtime.FlowError, match="most this step allows"):
        runtime.extend_ask(aid, "three", by_session="s-rev", **d.kw())
    assert d.rec()["deadline"] == deadline
    assert len(d.events("ask_extended")) == 2


@pytest.mark.parametrize("kwargs, says", [
    ({"reason": "", "by_session": "s-rev"}, "needs a reason"),
    ({"reason": "x", "seconds": 601, "by_session": "s-rev"}, "at most 600"),
    ({"reason": "x", "seconds": 0, "by_session": "s-rev"}, "above 0"),
    ({"reason": "x", "by_session": "s-other"}, "was not asked this"),
    ({"reason": "x", "by_session": "w1"}, "your own run"),
    ({"reason": "x", "by_session": ""}, "no session identity"),
])
def test_a_bad_extension_is_refused_and_changes_nothing(tmp_path, monkeypatch, kwargs, says):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    deadline = d.rec()["deadline"]
    reason = kwargs.pop("reason")
    seconds = kwargs.pop("seconds", None)
    with pytest.raises(runtime.FlowError, match=says):
        runtime.extend_ask(d.rec()["id"], reason, seconds, **kwargs, **d.kw())
    assert d.rec()["deadline"] == deadline and d.events("ask_extended") == []


def test_an_undeclared_ask_cannot_be_extended(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch, src=PLAIN)
    d.route()
    with pytest.raises(runtime.FlowError, match="does not allow extensions"):
        runtime.extend_ask(d.rec()["id"], "please", by_session="s-rev", **d.kw())


def test_the_next_reviewer_gets_its_own_extensions(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route(members=TWO)
    first = d.ask()["asked"][0]
    aid = d.rec()["id"]
    runtime.extend_ask(aid, "one", by_session=f"s-{first}", **d.kw())
    runtime.extend_ask(aid, "two", by_session=f"s-{first}", **d.kw())
    late = T0 + 900 + 1200 + 1
    d.tick(late)
    d.route(members=TWO, now=late)
    second = d.ask(late)["asked"][0]
    assert second != first
    out = runtime.extend_ask(aid, "mine", by_session=f"s-{second}", **d.kw(late))
    assert out["extensions_used"] == 1


def test_the_tool_finds_the_run_by_ask_id(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    aid = d.rec()["id"]
    out = asks.extend_by_id(aid, "via the tool", by_session="s-rev", now=T0)
    assert out["ask"] == aid and out["extensions_used"] == 1
    with pytest.raises(runtime.FlowError, match="no open request"):
        asks.extend_by_id(aid, "x", by_session="s-other", now=T0)
    listed = asks.pending_for("s-rev")
    assert listed and listed[0]["extensions_left"] == 1


def test_the_question_says_how_to_ask_for_time(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    text = asks.question_text(d.rec(), workflow="t", sender="w1", cwd=d.cwd, scope=SCOPE)
    assert "flow_ask_extend" in text and "300s are left" in text
    (tmp_path / "p").mkdir()
    d2 = Drv(tmp_path / "p", monkeypatch, src=PLAIN)
    d2.route()
    plain = asks.question_text(d2.rec(), workflow="t", sender="w1", cwd=d2.cwd, scope=SCOPE)
    assert "flow_ask_extend" not in plain and "reminder" not in plain


def test_the_mcp_tool_is_listed():
    from claude_launcher.cflow2 import mcp

    names = [t["name"] for t in mcp.TOOLS]
    assert "flow_ask_extend" in names
