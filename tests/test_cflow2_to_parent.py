"""``to-parent``: a person hands a question that fell to them to the run's
spawn parent (claunch-17ytf, user decision (b) in th-2d00e5).

The control sits beside ``retry`` on a person's card. The ask's ``from``
groups are not touched: the parent is never an automatic candidate, it is
asked only when a person says so, for the ask's own ``timeout``, and its
silence or abstention brings the question back to the person. The parent
learns how the question reached it (review m-4bb40680 item 2), and the person
reads who settled it once the card is gone (item 1).
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import asks, frontend, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

ASK = """
cflow: 2
name: t
nodes:
  a:
    prompt: a
    ask:
      prompt: land it or hold it?
      from: [{role: leader, connect: true}]
      otherwise: human
      timeout: 60
      options:
        request: {description: ask the leader to land it, outcome: ok}
        hold: {description: hold the round, outcome: ok}
        take-over: {description: a person takes it over, outcome: ok, by: user}
  b: {prompt: b}
body: {seq: [a, b]}
"""


class NoOne:
    """A roster in which nobody holds the role: every group is skipped."""

    mesh = "m"
    unreadable = False
    problem = ""
    wired = None

    def eligible(self, cand):
        return []

    def match(self, cand, **kw):
        return [], "nobody holds the role"


class Drv:
    """A run whose ask fell to a person; the driver ``w1`` has ``boss`` as parent."""

    def __init__(self, tmp_path, *, parent="boss", src=ASK):
        self.cwd = str(tmp_path)
        self.scope = "w1"
        runtime.start(frontend.compile_text(textwrap.dedent(src)), cwd=self.cwd,
                      scope=self.scope, caps={}, now=T0, driver="w1",
                      driver_parent=parent)
        self.parent = parent
        self.route()  # nobody holds the role: the ask falls to the person

    def kw(self, now=T0):
        return {"cwd": self.cwd, "scope": self.scope, "now": now}

    def rec(self):
        return next(iter((RunStore(self.cwd, self.scope).load_state().get("asks")
                          or {}).values()))

    def route(self, now=T0, parent_alive=None):
        plan = asks.plan_route(self.rec(), NoOne(), parent=self.parent,
                               parent_alive=parent_alive)
        runtime.ask_apply_route([plan], **self.kw(now))
        return plan

    def press(self, decision, now=T0 + 5, reason=None, **kw):
        return runtime.approve(None, decision=decision, reason=reason,
                               caller=runtime.CALLER_USER, by="user", **self.kw(now), **kw)

    def status(self, now=T0 + 6):
        return runtime.status(cwd=self.cwd, scope=self.scope, now=now, tick=False)

    def events(self, name):
        return [e for e in runtime.journal(cwd=self.cwd, scope=self.scope)
                if e["event"] == name]


def test_the_card_offers_to_parent_once_the_question_fell_to_a_person(tmp_path):
    d = Drv(tmp_path)
    assert d.rec()["resolution"] == runtime.RES_HUMAN
    card = d.status()["asks"][0]
    assert card["to_parent"] == "boss"
    assert card["handed"] is None
    assert "--option to-parent" in card["how"]


def test_to_parent_asks_the_parent_directly_and_its_answer_closes_the_ask(tmp_path):
    d = Drv(tmp_path)
    out = d.press(runtime.ASK_TO_PARENT, reason="you know this branch")
    assert out["answered"]["decision"] == runtime.ASK_TO_PARENT
    assert out["answered"]["parent"] == "boss"
    rec = d.rec()
    assert rec["resolution"] == runtime.RES_ROUTING
    assert rec["to_parent"]["pending"] and rec["to_parent"]["by"] == "user"
    plan = d.route(now=T0 + 6)
    # the parent, asked directly -- whatever its mesh role; the from groups
    # stay spent
    assert plan["direct"] == "parent" and plan["asked"] == [{"session": "boss",
                                                              "handle": "boss"}]
    rec = d.rec()
    assert rec["resolution"] == runtime.RES_ASKED
    assert rec["deadline"] == T0 + 6 + 60  # the ask's own timeout
    runtime.answer(rec["id"], "request", "the branch is ready", by_session="boss",
                   **d.kw(T0 + 20))
    rec = d.rec()
    assert rec["status"] == "answered"
    assert rec["answer"]["by"] == "boss" and rec["answer"]["via"] == runtime.ASK_TO_PARENT
    assert rec["to_parent"]["answered"]["decision"] == "request"
    st = d.status(T0 + 21)
    assert [t["label"] for t in st["tasks"]] == ["b"]
    # the person reads who settled their card (review m-4bb40680 item 1)
    [h] = st["handed_answers"]
    assert (h["by"], h["decision"], h["reason"], h["handed_by"]) == \
        ("boss", "request", "the branch is ready", "user")
    assert d.events("ask_to_parent")[0]["parent"] == "boss"


def test_the_parent_reads_how_the_question_reached_it(tmp_path):
    """Review m-4bb40680 item 2: the question says a person handed it over and
    why it had fallen to that person."""
    d = Drv(tmp_path)
    d.press(runtime.ASK_TO_PARENT, reason="you know this branch")
    d.route(now=T0 + 6)
    text = asks.question_text(d.rec(), workflow="t", sender="w1", cwd=d.cwd, scope=d.scope)
    assert "Handed to you by user with 'to-parent'" in text
    assert "no responder could be asked" in text
    assert "nobody holds the role" in text
    assert "you know this branch" in text
    assert "goes back to that person" in text


def test_a_timed_out_group_is_named_as_the_reason(tmp_path):
    rec = {"skipped": [{"reason": "no answer from lead within 60s"}]}
    assert runtime._fell_why(rec)["kind"] == "timeout"
    rec = {"skipped": [{"reason": "nobody holds the role"}]}
    assert runtime._fell_why(rec)["kind"] == "no-candidate"


@pytest.mark.parametrize("how", ["abstain", "timeout"])
def test_the_parents_silence_or_abstention_returns_it_to_the_person(tmp_path, how):
    d = Drv(tmp_path)
    d.press(runtime.ASK_TO_PARENT)
    d.route(now=T0 + 6)
    if how == "abstain":
        runtime.answer(d.rec()["id"], "abstain", "no basis", by_session="boss",
                       **d.kw(T0 + 10))
    else:
        runtime.status(cwd=d.cwd, scope=d.scope, now=T0 + 6 + 61, tick=True)
    rec = d.rec()
    assert rec["status"] == "open" and rec["resolution"] == runtime.RES_HUMAN
    assert rec["to_parent"]["pending"] is False and rec["to_parent"]["returned"]
    # the person may hand it over again, or answer it
    assert d.status(T0 + 70)["asks"][0]["to_parent"] == "boss"
    d.press("hold", now=T0 + 71)
    assert d.rec()["answer"]["by"] == "user"


def test_a_persons_option_is_still_refused_to_the_parent(tmp_path):
    d = Drv(tmp_path)
    d.press(runtime.ASK_TO_PARENT)
    d.route(now=T0 + 6)
    receipt = runtime.answer(d.rec()["id"], "take-over", "mine", by_session="boss",
                             **d.kw(T0 + 10))
    assert receipt["refused"] == "take-over"
    rec = d.rec()
    assert rec["status"] == "open" and rec["resolution"] == runtime.RES_HUMAN


def test_a_gone_parent_at_routing_returns_it_to_the_person(tmp_path):
    d = Drv(tmp_path)
    d.press(runtime.ASK_TO_PARENT)
    plan = d.route(now=T0 + 6, parent_alive=False)
    assert not plan["asked"] and "has exited" in plan["skipped"][0]["reason"]
    rec = d.rec()
    assert rec["resolution"] == runtime.RES_HUMAN and rec["to_parent"]["pending"] is False


def test_no_parent_refuses_and_changes_nothing(tmp_path):
    d = Drv(tmp_path, parent="")
    before = d.rec()
    assert d.status()["asks"][0]["to_parent"] is None
    with pytest.raises(runtime.FlowError, match="no parent session"):
        d.press(runtime.ASK_TO_PARENT)
    assert d.rec() == before


def test_an_exited_parent_is_refused_before_anything_is_written(tmp_path):
    d = Drv(tmp_path)
    before = d.rec()
    with pytest.raises(runtime.FlowError, match="has exited"):
        asks.human_approve(None, decision=runtime.ASK_TO_PARENT, by="user", cwd=d.cwd,
                           scope=d.scope, now=T0 + 5, alive_fn=lambda s: False,
                           nudge_fn=lambda *a: None)
    assert d.rec() == before


def test_a_live_parent_goes_through_the_persons_path(tmp_path):
    d = Drv(tmp_path)
    woke = []
    out = asks.human_approve(None, decision=runtime.ASK_TO_PARENT, by="user", cwd=d.cwd,
                             scope=d.scope, now=T0 + 5, alive_fn=lambda s: True,
                             nudge_fn=lambda s, m, c: woke.append(m))
    assert out["answered"]["decision"] == runtime.ASK_TO_PARENT
    assert woke and "handed an ask of your run to your parent boss" in woke[0]


@pytest.mark.parametrize("caller,by", [(runtime.CALLER_PARENT, "boss"),
                                       (runtime.CALLER_AGENT, "w1")])
def test_only_a_person_hands_it_over(tmp_path, caller, by):
    d = Drv(tmp_path)
    before = d.rec()
    with pytest.raises(runtime.FlowError):
        runtime.approve(None, decision=runtime.ASK_TO_PARENT, caller=caller,
                        by=by, **d.kw(T0 + 5))
    assert d.rec() == before


def test_a_parent_named_by_the_ask_still_cannot_hand_it_over(tmp_path):
    src = ASK.replace("from: [{role: leader, connect: true}]",
                      "from: [{role: leader, connect: true}, {role: parent}]")
    d = Drv(tmp_path, src=src, parent="boss")
    # the parent group is asked first by routing; let it run out to the person
    runtime.status(cwd=d.cwd, scope=d.scope, now=T0 + 61, tick=True)
    assert d.rec()["resolution"] == runtime.RES_HUMAN
    with pytest.raises(runtime.FlowError, match="person's control"):
        runtime.approve(None, decision=runtime.ASK_TO_PARENT,
                        caller=runtime.CALLER_PARENT, by="boss", **d.kw(T0 + 62))


def test_an_ask_still_routed_refuses_to_parent(tmp_path):
    src = ASK.replace("      otherwise: human\n", "      otherwise: human\n")
    d = Drv.__new__(Drv)
    d.cwd, d.scope, d.parent = str(tmp_path), "w1", "boss"
    runtime.start(frontend.compile_text(textwrap.dedent(src)), cwd=d.cwd, scope=d.scope,
                  caps={}, now=T0, driver="w1", driver_parent="boss")
    assert d.rec()["resolution"] == runtime.RES_ROUTING
    with pytest.raises(runtime.FlowError, match="has not fallen to a person"):
        d.press(runtime.ASK_TO_PARENT)


def test_retry_is_unchanged_and_clears_a_handover(tmp_path):
    d = Drv(tmp_path)
    d.press(runtime.ASK_TO_PARENT)
    d.route(now=T0 + 6)
    runtime.answer(d.rec()["id"], "abstain", "no basis", by_session="boss", **d.kw(T0 + 10))
    d.press(runtime.ASK_RETRY, now=T0 + 11)
    rec = d.rec()
    assert rec["group"] == 0 and rec["resolution"] == runtime.RES_ROUTING
    plan = d.route(now=T0 + 12)
    # back to the from groups, not to the parent
    assert not plan.get("direct") and rec["to_parent"]["pending"] is False
    assert d.rec()["resolution"] == runtime.RES_HUMAN


def test_an_ask_that_names_to_parent_keeps_the_name(tmp_path):
    src = ASK.replace("        hold: {description: hold the round, outcome: ok}\n",
                      "        hold: {description: hold the round, outcome: ok}\n"
                      "        to-parent: {description: its own option, outcome: ok}\n")
    d = Drv(tmp_path, src=src)
    assert d.status()["asks"][0]["to_parent"] is None
    d.press("to-parent")
    assert d.rec()["answer"]["decision"] == "to-parent"
