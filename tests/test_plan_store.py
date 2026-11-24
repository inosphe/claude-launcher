"""Session plan store (plan/store.py, claunch-7jzp8): the two
compare-and-swaps, results carried by node id across rewrites and set aside
when what they were given for changes, and the summary that says whether a
session may close."""

import pytest

from claude_launcher.plan import store as P

OPTS = [{"label": "A", "effect": "fast", "risk": "untested", "recommended": True},
        {"label": "B", "effect": "safe", "risk": "slow"}]


def plan(store, rev=0, **kw):
    doc = dict(title="Ship X", goal="X in one round",
               steps=[{"id": "s1", "title": "read code", "status": "done"},
                      {"id": "d1", "kind": "decision", "title": "storage", "options": OPTS,
                       "children": [{"id": "s2", "title": "write store"}]}],
               closure=[{"id": "v1", "kind": "verify", "title": "open the pane by hand"},
                        {"id": "f1", "kind": "followup", "title": "joint tree"}])
    doc.update(kw)
    return store.set("s1", "s1", rev, **doc, context={"project": "claunch"})


@pytest.fixture
def store(tmp_path):
    return P.PlanStore(tmp_path / "plan.sqlite3")


def test_set_shapes_the_plan_and_summary(store):
    p = plan(store)
    assert p["revision"] == 1 and p["context"] == {"project": "claunch"}
    d1 = p["steps"][1]
    assert d1["rev"] == 1 and d1["result"] is None and d1["children"][0]["status"] == "todo"
    assert p["closure"][1]["status"] == "open"
    s = p["summary"]
    assert (s["steps"], s["done"], s["decisions"], s["verify"], s["followups"]) == (2, 1, 1, 1, 1)
    assert s["waiting"] == 3 and s["closable"] is False
    assert {b["id"] for b in s["blockers"]} == {"d1", "s2", "v1", "f1"}


def test_only_the_owner_writes_and_only_the_user_decides(store):
    with pytest.raises(P.Forbidden):
        store.set("s2", "s1", 0, title="t")
    with pytest.raises(P.Forbidden):
        store.set(P.USER, "s1", 0, title="t")
    plan(store)
    with pytest.raises(P.Forbidden):
        store.decide("s1", "s1", "d1", 1, choice="A")
    with pytest.raises(P.Forbidden):
        store.patch("s2", "s1", "s1", status="todo")


def test_whole_plan_write_is_refused_over_a_decision_it_has_not_read(store):
    plan(store)
    store.decide(P.USER, "s1", "d1", 1, choice="B", note="safer")
    with pytest.raises(P.Conflict) as exc:
        plan(store, rev=1)
    assert exc.value.current["revision"] == 2
    again = plan(store, rev=2)          # read, rewritten with the same ids
    assert again["steps"][1]["result"]["choice"] == "B"


def test_a_step_status_does_not_refuse_the_users_click(store):
    plan(store)
    store.patch("s1", "s1", "s2", status="doing")
    res = store.decide(P.USER, "s1", "d1", 1, choice="A")
    assert res["node"]["result"]["choice"] == "A"
    assert res["plan"]["summary"]["current"] == "write store"
    # the children survive a patch on their parent (an answered decision rewords only on reopen)
    after = store.patch("s1", "s1", "d1", detail="more", reopen="more context")["plan"]
    assert after["steps"][1]["children"][0]["id"] == "s2"


def test_rewording_sets_the_result_aside_and_asks_again(store):
    plan(store)
    store.decide(P.USER, "s1", "d1", 1, choice="A")
    more = [*OPTS, {"label": "C", "effect": "e", "risk": "r"}]
    with pytest.raises(P.PlanError, match="already answered decision d1"):
        store.patch("s1", "s1", "d1", options=more)             # the user's answer is not dropped unasked
    out = store.patch("s1", "s1", "d1", options=more, reopen="C 를 더했다")
    node = out["node"]
    assert node["reopened"]["reason"] == "C 를 더했다"
    assert node["rev"] == 2 and node["result"] is None and node["previous"]["choice"] == "A"
    with pytest.raises(P.Conflict):
        store.decide(P.USER, "s1", "d1", 1, choice="A")
    assert store.decide(P.USER, "s1", "d1", 2, choice="C")["node"]["result"]["choice"] == "C"


def test_decisions_are_checked_per_kind(store):
    plan(store)
    with pytest.raises(P.PlanError):
        store.decide(P.USER, "s1", "d1", 1, choice="Z")
    with pytest.raises(P.PlanError):
        store.decide(P.USER, "s1", "v1", 1, verdict="failed")       # needs a note
    with pytest.raises(P.PlanError):
        store.decide(P.USER, "s1", "s1", 1, choice="A")             # a step is the session's
    with pytest.raises(P.PlanError):
        store.decide(P.USER, "s1", "f1", 1, verdict="passed")       # a followup takes an action


def test_closable_when_every_blocker_is_settled(store):
    plan(store)
    store.decide(P.USER, "s1", "d1", 1, choice="A")
    store.patch("s1", "s1", "s2", status="done")
    store.decide(P.USER, "s1", "v1", 1, verdict="failed", note="button missing")
    p = store.get("s1")
    assert [b["who"] for b in p["summary"]["blockers"]] == ["session", "user"]
    store.decide(P.USER, "s1", "v1", 1, verdict="passed")
    store.decide(P.USER, "s1", "f1", 1, action="issue")
    p = store.get("s1")
    assert p["summary"]["blockers"][0]["why"] == "followup kept (issue) and not done"
    p = store.patch("s1", "s1", "f1", status="done")["plan"]
    assert p["summary"]["closable"] is True and p["summary"]["waiting"] == 0
    rail = store.rail()["s1"]
    assert rail["closable"] is True and "blockers" not in rail and rail["context"]["project"] == "claunch"


def test_validation(store):
    with pytest.raises(P.PlanError):
        store.set("s1", "s1", 0, title="t", steps=[{"kind": "decision", "title": "x", "options": OPTS[:1]}])
    with pytest.raises(P.PlanError):
        store.set("s1", "s1", 0, title="t", steps=[{"id": "a", "title": "x"}, {"id": "a", "title": "y"}])
    with pytest.raises(P.PlanError):
        store.set("s1", "s1", 0, title="t", closure=[{"kind": "step", "title": "x"}])
    with pytest.raises(P.PlanError):
        store.set("s1", "s1", 0, title="t", steps=[{"title": "x", "status": "finished"}])
    minted = store.set("s1", "s1", 0, title="t", steps=[{"title": "x"}])
    assert minted["steps"][0]["id"].startswith("n-")


def test_the_rediscuss_choice_settles_nothing_and_the_session_reworks_it(store):
    """claunch-fiv0g: every decision carries the store's own 「결정 불가 -
    재논의 요망」. It is not a pick: no result, so the decision stays open and
    waiting on the user, and the session's rewrite is what asks again."""
    plan(store)
    res = store.decide(P.USER, "s1", "d1", 1, choice=P.REDISCUSS, note="both look wrong")
    assert res["rediscuss"] == {"note": "both look wrong", "at": res["rediscuss"]["at"]}
    node = res["node"]
    assert node["result"] is None and node["rediscussed"]["note"] == "both look wrong"
    s = res["plan"]["summary"]
    assert s["waiting_decisions"] == 1 and s["decisions"] == 1
    assert {b["id"] for b in s["blockers"]} >= {"d1"}
    # a session write that only says the same thing keeps the request (see the
    # default test below); rewording what the user reads is the answer -- the
    # request clears and the user is asked on the new text
    reworded = store.patch("s1", "s1", "d1", detail="where to keep it")["node"]
    assert "rediscussed" not in reworded and reworded["rev"] == 2
    after = store.patch("s1", "s1", "d1", options=[{"label": "A", "effect": "e", "risk": "r"},
                                                   {"label": "B", "effect": "e2", "risk": "r2"}])["node"]
    assert "rediscussed" not in after and after["result"] is None
    assert store.decide(P.USER, "s1", "d1", after["rev"], choice="B")["node"]["result"]["choice"] == "B"


def test_rediscuss_sets_aside_a_choice_the_session_already_took(store):
    """The user's re-discussion also withdraws the session's default pick:
    the decision goes back to waiting on the user (claunch-fiv0g)."""
    with_default = [{**OPTS[0], "default": True}, OPTS[1]]
    plan(store, steps=[{"id": "d1", "kind": "decision", "title": "storage", "options": with_default}])
    assert store.get("s1")["steps"][0]["result"]["by"] == "agent"
    res = store.decide(P.USER, "s1", "d1", 1, choice=P.REDISCUSS)
    assert res["node"]["result"] is None and res["previous"]["by"] == "agent"
    assert res["plan"]["summary"]["waiting_decisions"] == 1
    assert res["plan"]["summary"]["auto"] == 0
    # a whole-plan rewrite with the same text does not quietly take the default
    # again: the request stands until the session actually reworks it
    again = store.set("s1", "s1", res["plan"]["revision"], title="t", steps=[
        {"id": "d1", "kind": "decision", "title": "storage", "options": with_default}])
    assert again["steps"][0]["result"] is None and again["steps"][0]["rediscussed"]["at"]
    assert again["summary"]["waiting_decisions"] == 1
    # ... and a reworded decision does not take the default before the user
    # sees it either: their re-discussion is answered by asking them again
    reworded = store.patch("s1", "s1", "d1", detail="two storages")["plan"]
    assert reworded["steps"][0]["result"] is None and reworded["summary"]["waiting_decisions"] == 1


def test_the_rediscuss_label_is_reserved_for_the_store(store):
    with pytest.raises(P.PlanError) as exc:
        store.set("s1", "s1", 0, title="t", steps=[
            {"id": "d1", "kind": "decision", "title": "x",
             "options": [{"label": P.REDISCUSS, "effect": "e", "risk": "r"}, OPTS[0]]}])
    assert P.REDISCUSS in str(exc.value) and "reserved" in str(exc.value)
    plan(store)
    with pytest.raises(P.PlanError):
        store.patch("s1", "s1", "d1", options=[{"label": P.REDISCUSS, "effect": "e", "risk": "r"}, OPTS[0]])


def test_a_choice_answers_the_rediscuss_request_and_clears_it(store):
    """claunch-ruk2x: the user's re-discussion can be answered by the user
    themselves -- picking one of the options the session offered. The request
    settles then; left standing, the pane keeps the node marked 「재논의
    요청됨」 with its re-discuss button hidden, and a rewrite that says the
    same thing carries the flag forward again (carry copies it)."""
    with_default = [{**OPTS[0], "default": True}, OPTS[1]]
    steps = [{"id": "d1", "kind": "decision", "title": "storage", "options": with_default}]
    plan(store, steps=steps)
    asked = store.decide(P.USER, "s1", "d1", 1, choice=P.REDISCUSS)
    assert asked["node"]["rediscussed"]["at"]
    chosen = store.decide(P.USER, "s1", "d1", asked["node"]["rev"], choice="B")
    assert "rediscussed" not in chosen["node"] and chosen["node"]["result"]["choice"] == "B"
    assert chosen["plan"]["summary"]["waiting_decisions"] == 0
    # a rewrite that says the same thing keeps the user's choice and does not
    # resurrect the request with it
    again = store.set("s1", "s1", chosen["plan"]["revision"], title="Ship X", steps=steps)
    node = again["steps"][0]
    assert "rediscussed" not in node and node["result"]["choice"] == "B"


def test_clear_and_feedback(store):
    plan(store)
    fb = store.feedback(P.USER, "s1", text="too big", node="s2")
    assert fb["node"]["id"] == "s2"
    with pytest.raises(P.Conflict):
        store.clear("s1", "s1", 5)
    store.clear("s1", "s1", 1)
    assert store.get("s1") is None


# -- a quick-fork's copy (claunch-yydhs) ---------------------------------- #

def test_copy_carries_the_plan_as_it_stands_and_leaves_the_source(store):
    plan(store)
    store.decide(P.USER, "s1", "d1", 1, choice="A")
    assert store.copy("s1", "s1-qf1") is True
    src, dst = store.get("s1"), store.get("s1-qf1")
    assert dst["revision"] == 1
    assert dst["title"] == src["title"] and dst["goal"] == src["goal"]
    assert dst["steps"] == src["steps"] and dst["closure"] == src["closure"]
    # the user's decision rode its node: the copy is not asked again
    assert dst["steps"][1]["result"]["choice"] == "A"
    assert dst["summary"]["waiting"] == src["summary"]["waiting"]
    # the source is untouched -- its revision did not move
    assert src["revision"] == 2


def test_copy_lands_nothing_when_either_side_is_empty(store):
    assert store.copy("s1", "s1-qf1") is False      # no plan at the source
    plan(store)
    assert store.copy("s1", "s1-qf1") is True
    assert store.copy("s1", "s1-qf1") is False      # the target already has one
    assert store.get("s1-qf1")["revision"] == 1
