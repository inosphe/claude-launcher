"""A responder that ran out of its deadline is not asked again in the same run
(claunch-az237.29).

The rule under test. When an ``ask`` reaches its deadline unanswered, the
handles it waited on are recorded on that ask (``rec["expired"]``) beside the
``ask_timeout`` journal line. A later question of the *same node* in the same
run reads those records and skips the whole candidate group that holds one of
them (``asks.plan_route``'s ``expired``), instead of spending another deadline
of the same length on a responder the run has already seen stay silent.

The deadline itself is not touched: the run skips, it does not shorten (user
decision th-b9775b — the peer-review ask keeps ``timeout: 900``,
``remind_before: 300`` and ``extend: {max: 2, seconds: 600}``). A question
that was *withdrawn* is not a no-answer: ``ask_withdrawn`` also accompanies
cancellation and an answer given elsewhere, so it marks nobody. And the memory
is the run's, not the machine's: the next run asks again.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow import responders
from claude_launcher.cflow2 import asks, frontend, runtime

T0 = 1_000_000.0
SCOPE = "w1"

# One ask node visited twice (a foreach of two items): a child reviewer first,
# then its leader. The second visit is a new question of the same node -- the
# case the rule is for.
LOOP = """
data: {xs: [one, two]}
nodes:
  a:
    prompt: a
    ask:
      prompt: "pass or changes?"
      from:
        - {role: reviewer, scope: descendant}
        - {role: leader, scope: ancestor}
      otherwise: human
      timeout: 900
      options:
        pass: {outcome: ok, description: ship it}
        changes: {outcome: changes, description: fix it}
body:
  foreach: {in: "$data.xs", as: x, do: a}
"""

MEMBERS = {"rev": "reviewer", "lead": "leader"}


def _compile(src):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


def _member(handle, role):
    return responders.Responder(session=f"s-{handle}", handle=handle, role=role,
                                local=True, reachability="idle")


def _pool_obj(members=None):
    members = dict(members or MEMBERS)
    return responders.Pool(
        mesh="m", me="w1",
        members={h: _member(h, r) for h, r in members.items()},
        reachable=set(members),
        descendants={h for h, r in members.items() if r == "reviewer"},
        ancestors=sorted(h for h, r in members.items() if r == "leader"),
        siblings=set())


def _pool_fn(members=None):
    pool = _pool_obj(members)
    return lambda **_: pool


class Drv:
    def __init__(self, tmp_path, monkeypatch, src=LOOP):
        self.cwd = str(tmp_path / "repo")
        (tmp_path / "repo").mkdir()
        runtime.start(_compile(src), cwd=self.cwd, scope=SCOPE, caps={}, now=T0,
                      driver="w1", mesh="m")
        monkeypatch.setattr(runtime, "REMIND_FN", lambda item, sender: None)
        monkeypatch.setattr(runtime, "WITHDRAW_FN", lambda item, sender: None)

    def kw(self, now=T0):
        return {"cwd": self.cwd, "scope": SCOPE, "now": now}

    def route(self, members=None, now=T0):
        asks.route(pool_fn=_pool_fn(members), deliver_fn=lambda rec, ctx: None,
                   nudge_fn=lambda *a, **k: [], **self.kw(now))

    def tick(self, now):
        return runtime.wait_tick(now=now, cwd=self.cwd, scope=SCOPE)

    def ask(self, now=T0):
        return runtime.status(tick=False, **self.kw(now))["asks"][0]

    def rec(self):
        st = runtime.RunStore(self.cwd, SCOPE)
        return next(iter(st.load_state()["asks"].values()))

    def events(self, kind):
        return [e for e in runtime.journal(cwd=self.cwd, scope=SCOPE)
                if e.get("event") == kind]


# -- the record -----------------------------------------------------------------


def test_a_timeout_records_who_ran_out_of_time(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    assert d.ask()["asked"] == ["rev"]
    assert not d.rec().get("expired")
    d.tick(T0 + 901)
    assert d.events("ask_timeout")[0]["asked"] == ["rev"]
    assert d.rec()["expired"] == ["rev"]


def test_a_withdrawal_marks_nobody(tmp_path, monkeypatch):
    """``ask_withdrawn`` is not a no-answer: it also closes the question for
    the responders still holding it when someone else answered, or when the
    run moved on. Nobody who was merely withdrawn is marked."""
    src = LOOP.replace(
        "      from:\n"
        "        - {role: reviewer, scope: descendant}\n"
        "        - {role: leader, scope: ancestor}",
        "      from: [{role: leader, scope: ancestor}]")
    d = Drv(tmp_path, monkeypatch, src=src)
    d.route({"l1": "leader", "l2": "leader"})
    assert sorted(d.ask()["asked"]) == ["l1", "l2"]
    aid = d.rec()["id"]
    runtime.answer(aid, "pass", "ok", by_session="s-l1", **d.kw(T0 + 10))
    assert d.events("ask_withdrawn")
    st = runtime.RunStore(d.cwd, SCOPE).load_state()
    assert not st["asks"][aid].get("expired")


# -- the skip -------------------------------------------------------------------


def test_the_second_question_skips_the_group_that_timed_out(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    assert d.ask()["asked"] == ["rev"]
    d.tick(T0 + 901)  # rev's deadline passes unanswered
    # inside the same question the group moves on to the next member, then to
    # the next group -- that is the routing that already existed
    d.route(now=T0 + 901)
    assert d.ask(T0 + 901)["asked"] == ["lead"]
    runtime.answer(d.rec()["id"], "pass", "ok", by_session="s-lead", **d.kw(T0 + 950))
    # the loop's second visit is a NEW question of the same node
    d.route(now=T0 + 960)
    second = d.ask(T0 + 960)
    assert second["asked"] == ["lead"]
    assert len(runtime.RunStore(d.cwd, SCOPE).load_state()["asks"]) == 2
    skip = [s for s in d.events("fallback") if "deadline earlier in this run" in
            str(s.get("cause"))]
    assert skip and "rev" in skip[0]["cause"]
    assert skip[0]["route"] == "group 0 -> next group"


def test_without_an_expiry_the_first_group_is_asked_again(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    assert d.ask()["asked"] == ["rev"]
    runtime.answer(d.rec()["id"], "pass", "ok", by_session="s-rev", **d.kw(T0 + 10))
    d.route(now=T0 + 20)
    assert d.ask(T0 + 20)["asked"] == ["rev"]


def test_an_abstention_does_not_skip_the_group_later(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route()
    runtime.answer(d.rec()["id"], "abstain", "no basis", by_session="s-rev",
                   **d.kw(T0 + 10))
    d.route(now=T0 + 20)
    assert d.ask(T0 + 20)["asked"] == ["lead"]
    runtime.answer(d.rec()["id"], "pass", "ok", by_session="s-lead", **d.kw(T0 + 30))
    d.route(now=T0 + 40)
    assert d.ask(T0 + 40)["asked"] == ["rev"]


# -- what the planner reads -----------------------------------------------------


def test_the_run_memory_is_the_same_node_and_not_this_ask():
    state = {"asks": {
        "ask2-a": {"id": "ask2-a", "node": "peer-review", "expired": ["rev"]},
        "ask2-b": {"id": "ask2-b", "node": "another-node", "expired": ["lead"]},
        "ask2-c": {"id": "ask2-c", "node": "peer-review", "expired": ["self-kept"]},
    }}
    assert asks.expired_in_run(state, {"id": "ask2-c", "node": "peer-review"}) == \
        frozenset({"rev"})
    assert asks.expired_in_run(state, {"id": "ask2-d", "node": "elsewhere"}) == frozenset()


def test_the_planner_skips_the_group_and_says_why():
    rec = {"id": "ask2-x", "node": "peer-review", "group": 0, "from": [
        {"role": "reviewer", "scope": "descendant"},
        {"role": "leader", "scope": "ancestor"}]}
    plan = asks.plan_route(rec, _pool_obj(), expired=frozenset({"rev"}))
    assert plan["asked"][0]["handle"] == "lead"
    assert plan["skipped"][0]["group"] == 0
    assert plan["skipped"][0]["reason"] == (
        "rev ran out its deadline earlier in this run, so this group is not "
        "asked again in it")


@pytest.mark.parametrize("expired, asked", [
    (frozenset(), "rev"),
    (frozenset({"lead"}), "rev"),
    (frozenset({"rev"}), "lead"),
])
def test_only_the_group_holding_an_expired_handle_is_skipped(expired, asked):
    rec = {"id": "ask2-x", "node": "peer-review", "group": 0, "from": [
        {"role": "reviewer", "scope": "descendant"},
        {"role": "leader", "scope": "ancestor"}]}
    plan = asks.plan_route(rec, _pool_obj(), expired=expired)
    assert plan["asked"][0]["handle"] == asked


def test_the_canonical_peer_review_keeps_its_deadline():
    """The rule skips, it does not shorten: the change of claunch-az237.29
    leaves the deadline care of the canonical ask exactly as it was."""
    from pathlib import Path

    import claude_launcher

    path = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"
    a = frontend.compile_file(path).node("round/land/peer-review").get("ask")
    assert (a["timeout"], a["remind_before"], a["extend"]) == \
        (900.0, 300.0, {"max": 2, "seconds": 600.0})
