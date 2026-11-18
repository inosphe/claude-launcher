"""A decision the user answered is not set aside by the session rewording it
(claunch-qbrii).

s7073 rewrote its whole plan with plan_set to fix the plan's title; three
decisions the user had answered went out with slightly edited detail, and
the store moved each answer to ``previous`` and put the decision back in
front of the user -- no error, only ``waiting_decisions`` going up. The
store now refuses such a write and asks again only on purpose, through
``patch(..., reopen=<reason>)``. The session's own default and a decision
under re-discussion hold no user answer and keep the old rule.
"""

from __future__ import annotations

import pytest

from claude_launcher.plan import store as P

A = {"label": "A", "effect": "fast", "risk": "untested"}
B = {"label": "B", "effect": "safe", "risk": "slow"}


@pytest.fixture
def store(tmp_path):
    return P.PlanStore(tmp_path / "plan.sqlite3")


def _decision(**kw):
    return {"id": "d1", "kind": "decision", "title": "storage", "detail": "which store", "options": [A, B], **kw}


def _set(store, rev, plan_title="Ship X", **d):
    return store.set("s1", "s1", rev, title=plan_title,
                     steps=[{"id": "s1", "title": "read code"}, _decision(**d)])


def _answered(store):
    p = _set(store, 0)
    return store.decide(P.USER, "s1", "d1", 1, choice="B", note="safer")["plan"]


def test_a_whole_plan_rewrite_that_rewords_an_answered_decision_is_refused(store):
    p = _answered(store)
    with pytest.raises(P.PlanError) as exc:
        _set(store, p["revision"], plan_title="Ship X, renamed", detail="which store (measured)")
    assert "d1" in str(exc.value) and "reopen" in str(exc.value)
    after = store.get("s1")
    assert after["revision"] == p["revision"] and after["title"] == "Ship X"     # nothing written
    d1 = after["steps"][1]
    assert d1["result"]["choice"] == "B" and d1["rev"] == 1 and "previous" not in d1
    assert after["summary"]["waiting_decisions"] == 0


@pytest.mark.parametrize("change", [{"title": "storage engine"}, {"options": [A, {**B, "risk": "slower"}]}])
def test_title_and_options_are_guarded_too(store, change):
    p = _answered(store)
    with pytest.raises(P.PlanError):
        _set(store, p["revision"], **change)
    with pytest.raises(P.PlanError):
        store.patch("s1", "s1", "d1", **change)
    assert store.get("s1")["steps"][1]["result"]["choice"] == "B"


def test_the_same_words_resent_keep_the_answer(store):
    """The s7073 rewrite done right: only the plan's title changes."""
    p = _answered(store)
    p = _set(store, p["revision"], plan_title="Ship X, renamed")
    d1 = p["steps"][1]
    assert p["title"] == "Ship X, renamed"
    assert d1["result"]["choice"] == "B" and d1["result"]["by"] == P.USER and d1["rev"] == 1
    assert p["summary"]["waiting_decisions"] == 0


def test_reopen_asks_the_user_again_on_the_new_words(store):
    _answered(store)
    res = store.patch("s1", "s1", "d1", detail="which store, now with C in mind", reopen="C 가 새로 생겼다")
    d1 = res["node"]
    assert d1["result"] is None and d1["previous"]["choice"] == "B" and d1["rev"] == 2
    assert d1["reopened"]["reason"] == "C 가 새로 생겼다"
    assert res["plan"]["summary"]["waiting_decisions"] == 1
    # the decision now holds no answer: the session may go on rewriting it
    p = _set(store, res["plan"]["revision"], detail="which store, final words")
    assert p["steps"][1]["result"] is None
    with pytest.raises(P.Conflict):
        store.decide(P.USER, "s1", "d1", 1, choice="A")                # the old words' rev
    ok = store.decide(P.USER, "s1", "d1", p["steps"][1]["rev"], choice="A")
    assert ok["node"]["result"]["choice"] == "A" and "reopened" not in ok["node"]


def test_reopen_with_the_same_words_asks_again(store):
    _answered(store)
    d1 = store.patch("s1", "s1", "d1", reopen="전제가 바뀌었다")["node"]
    assert d1["result"] is None and d1["previous"]["choice"] == "B" and d1["rev"] == 2


def test_reopen_needs_an_answer_to_reopen(store):
    _set(store, 0)
    with pytest.raises(P.PlanError, match="no settled result"):
        store.patch("s1", "s1", "d1", reopen="why")


def test_the_sessions_own_default_is_not_guarded(store):
    p = _set(store, 0, options=[{**A, "default": True}, B])
    assert p["steps"][1]["result"]["by"] == "agent"
    p = _set(store, p["revision"], detail="reworded", options=[{**A, "default": True}, B])
    assert p["steps"][1]["result"]["by"] == "agent" and p["summary"]["waiting_decisions"] == 0


def test_a_decision_under_rediscussion_is_rewritten_without_reopen(store):
    _set(store, 0)
    res = store.decide(P.USER, "s1", "d1", 1, choice=P.REDISCUSS, note="none fits")
    p = _set(store, res["plan"]["revision"], options=[A, B, {"label": "C", "effect": "e", "risk": "r"}])
    d1 = p["steps"][1]
    assert d1["result"] is None and d1["rev"] == 2
