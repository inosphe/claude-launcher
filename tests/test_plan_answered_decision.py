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


# -- kind change, id change, leaving out (claunch-uvs3q) ----------------------

def _unchanged(store, p):
    after = store.get("s1")
    assert after["revision"] == p["revision"]
    d1 = after["steps"][1]
    assert d1["kind"] == "decision" and d1["result"]["choice"] == "B" and d1["rev"] == 1
    assert "previous" not in d1 and after["summary"]["waiting_decisions"] == 0


def test_rewriting_an_answered_decision_as_a_done_step_is_refused(store):
    """s7073's workaround: same id, kind: step, status done, the answer moved into detail."""
    p = _answered(store)
    with pytest.raises(P.PlanError) as exc:
        store.set("s1", "s1", p["revision"], title="Ship X",
                  steps=[{"id": "s1", "title": "read code"},
                         {"id": "d1", "kind": "step", "title": "storage: B", "detail": "user chose B", "status": "done"}])
    assert "d1" in str(exc.value) and "reopen" in str(exc.value)
    _unchanged(store, p)


def test_giving_an_answered_decision_another_id_is_refused(store):
    p = _answered(store)
    with pytest.raises(P.PlanError) as exc:
        store.set("s1", "s1", p["revision"], title="Ship X",
                  steps=[{"id": "s1", "title": "read code"}, {**_decision(), "id": "d-storage"}])
    assert "d1" in str(exc.value) and "reopen" in str(exc.value)
    _unchanged(store, p)


def test_leaving_an_answered_decision_out_is_refused(store):
    p = _answered(store)
    with pytest.raises(P.PlanError) as exc:
        store.set("s1", "s1", p["revision"], title="Ship X", steps=[{"id": "s1", "title": "read code"}])
    assert "d1" in str(exc.value) and "reopen" in str(exc.value)
    _unchanged(store, p)


def test_dropping_the_step_that_holds_an_answered_decision_is_refused(store):
    p = store.set("s1", "s1", 0, title="Ship X",
                  steps=[{"id": "s1", "title": "phase", "children": [_decision()]}])
    p = store.decide(P.USER, "s1", "d1", 1, choice="B")["plan"]
    with pytest.raises(P.PlanError, match="d1"):
        store.set("s1", "s1", p["revision"], title="Ship X", steps=[{"id": "s2", "title": "other"}])
    assert store.get("s1")["revision"] == p["revision"]


def test_a_reopened_decision_may_then_be_left_out(store):
    _answered(store)
    res = store.patch("s1", "s1", "d1", reopen="이 결정은 더 필요 없다")
    p = store.set("s1", "s1", res["plan"]["revision"], title="Ship X", steps=[{"id": "s1", "title": "read code"}])
    assert [n["id"] for n in p["steps"]] == ["s1"]


def test_a_decision_holding_only_the_sessions_default_may_be_left_out(store):
    p = _set(store, 0, options=[{**A, "default": True}, B])
    p = store.set("s1", "s1", p["revision"], title="Ship X", steps=[{"id": "s1", "title": "read code"}])
    assert [n["id"] for n in p["steps"]] == ["s1"]


def test_reopen_takes_a_decision_answered_by_the_sessions_default(store):
    """claunch-gh58z: the wording says so now; the behaviour was already this."""
    _set(store, 0, options=[{**A, "default": True}, B])
    d1 = store.patch("s1", "s1", "d1", reopen="사용자에게 직접 묻는다")["node"]
    assert d1["result"] is None and d1["previous"]["by"] == "agent" and d1["reopened"]


def test_reopen_error_names_the_default_too(store):
    _set(store, 0)
    with pytest.raises(P.PlanError) as exc:
        store.patch("s1", "s1", "d1", reopen="why")
    assert "own default" in str(exc.value)
