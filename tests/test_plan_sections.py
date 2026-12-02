"""The plan's invariant and stance sections (plan/store.py, claunch-sq0g4.1):
round trip, what waits on the user, the user's rulings, the refusals that keep
a ruled item from being rewritten away, rounds, and plans without the sections."""

import json
import sqlite3

import pytest

from claude_launcher.plan import store as P

INV = [{"id": "i-obv", "title": "the public API keeps its signatures", "class": "obvious"},
       {"id": "i-jdg", "title": "no data is migrated in place", "detail": "rollback has no copy", "class": "judgment"}]
STANCE = {"risk": {"level": "conservative", "why": "shared daemon"},
          "exploration": {"level": "standard", "why": "touches two modules"},
          "refactor": {"level": "conservative", "why": "scope is one feature"}}


@pytest.fixture
def store(tmp_path):
    return P.PlanStore(tmp_path / "plan.sqlite3")


def write(store, rev=0, **kw):
    doc = dict(title="Ship X", steps=[{"id": "s1", "title": "write it"}], invariants=INV, stance=STANCE)
    doc.update(kw)
    return store.set("s1", "s1", rev, **doc)


def node(plan, nid):
    return next(n for n in plan["invariants"] if n["id"] == nid)


def test_round_trip_keeps_both_sections(store):
    p = write(store)
    assert [n["id"] for n in p["invariants"]] == ["i-obv", "i-jdg"]
    jdg = node(p, "i-jdg")
    assert (jdg["kind"], jdg["class"], jdg["detail"], jdg["rev"], jdg["result"]) == (
        "invariant", "judgment", "rollback has no copy", 1, None)
    assert p["stance"]["risk"]["level"] == "conservative" and p["stance"]["risk"]["by"] == "session"
    assert list(p["stance"]) == list(P.AXES)
    again = store.get("s1")
    assert again["invariants"] == p["invariants"] and again["stance"] == p["stance"]


def test_a_class_defaults_to_judgment_and_is_checked(store):
    p = write(store, invariants=[{"id": "i1", "title": "t"}])
    assert p["invariants"][0]["class"] == "judgment"
    with pytest.raises(P.PlanError, match="class is one of"):
        write(store, rev=1, invariants=[{"id": "i1", "title": "t", "class": "maybe"}])
    with pytest.raises(P.PlanError, match="only an invariant has a class"):
        write(store, rev=1, steps=[{"id": "s1", "title": "x", "class": "obvious"}])


def test_only_an_unjudged_judgment_item_waits(store):
    s = write(store)["summary"]
    assert (s["invariants"], s["waiting_invariants"]) == (2, 1)
    assert s["waiting_decisions"] == 1 and s["waiting"] == 1       # the start gate reads waiting_decisions
    assert [b for b in s["blockers"] if b["kind"] == "invariant"] == [
        {"id": "i-jdg", "kind": "invariant", "title": "no data is migrated in place",
         "why": "judgment needed", "who": "user"}]
    assert s["stance"] == {"risk": "conservative", "exploration": "standard", "refactor": "conservative"}


def test_the_stance_never_waits(store):
    s = write(store, invariants=[])["summary"]
    assert s["waiting"] == 0 and s["waiting_decisions"] == 0 and s["invariants"] == 0
    assert s["closable"] is False        # the step is todo; the stance is not a blocker
    assert all(b["kind"] != "stance" for b in s["blockers"])


def test_agree_and_exclude_settle_and_are_results(store):
    write(store)
    res = store.decide(P.USER, "s1", "i-jdg", 1, ruling="agree", note="fine")
    assert res["node"]["result"]["ruling"] == "agree" and res["node"]["result"]["by"] == "user"
    assert res["plan"]["summary"]["waiting_decisions"] == 0
    res = store.decide(P.USER, "s1", "i-obv", 1, ruling="exclude")
    assert res["plan"]["summary"]["waiting_decisions"] == 0
    assert P.invariant_state(res["node"]) == "exclude"


def test_revise_keeps_the_item_waiting_and_the_session_rewords_without_reopen(store):
    write(store)
    res = store.decide(P.USER, "s1", "i-jdg", 1, ruling="revise", note="say which data")
    node_ = res["node"]
    assert node_["result"] is None and node_["revision_requested"]["note"] == "say which data"
    assert P.invariant_state(node_) == "revision_requested"
    assert res["plan"]["summary"]["waiting_decisions"] == 1 and res["revise"]["note"] == "say which data"
    # an echo of the same words does not dodge the request
    p = store.get("s1")
    same = write(store, rev=p["revision"], invariants=p["invariants"])
    assert node(same, "i-jdg")["revision_requested"]["note"] == "say which data"
    assert same["summary"]["waiting_decisions"] == 1
    # rewording answers it; a judgment item then waits for a ruling again
    worded = [INV[0], {**INV[1], "title": "no stored data is migrated in place"}]
    p = write(store, rev=same["revision"], invariants=worded)
    jdg = node(p, "i-jdg")
    assert "revision_requested" not in jdg and jdg["revised_from"]["note"] == "say which data"
    assert jdg["rev"] == 2 and p["summary"]["waiting_decisions"] == 1
    p = store.decide(P.USER, "s1", "i-jdg", 2, ruling="agree")["plan"]
    assert p["summary"]["waiting_decisions"] == 0


def test_revise_needs_a_note_and_a_ruling_is_checked(store):
    write(store)
    with pytest.raises(P.PlanError, match="needs a note"):
        store.decide(P.USER, "s1", "i-jdg", 1, ruling="revise")
    with pytest.raises(P.PlanError, match="ruling is one of"):
        store.decide(P.USER, "s1", "i-jdg", 1, ruling="maybe")
    with pytest.raises(P.PlanError, match="takes ruling"):
        store.decide(P.USER, "s1", "i-jdg", 1, choice="A")
    with pytest.raises(P.Forbidden):
        store.decide("s1", "s1", "i-jdg", 1, ruling="agree")


def test_an_obvious_item_the_user_revises_becomes_judgment_and_stays_waiting(store):
    write(store)
    res = store.decide(P.USER, "s1", "i-obv", 1, ruling="revise", note="signatures may add a kwarg")
    n = res["node"]
    assert (n["class"], n["class_was"], n["rev"]) == ("judgment", "obvious", 2)
    assert res["plan"]["summary"]["waiting_decisions"] == 2
    # the session writing class obvious back cannot make it adopted again
    p = store.get("s1")
    inv = [{**x, "title": "the public API keeps its signatures; kwargs may be added"} if x["id"] == "i-obv" else x
           for x in p["invariants"]]
    inv = [{**x, "class": "obvious"} if x["id"] == "i-obv" else x for x in inv]
    p = write(store, rev=p["revision"], invariants=inv)
    n = node(p, "i-obv")
    assert (n["class"], n["class_was"]) == ("judgment", "obvious")
    assert p["summary"]["waiting_decisions"] == 2          # pending its ruling now
    p = store.decide(P.USER, "s1", "i-obv", n["rev"], ruling="agree")["plan"]
    assert p["summary"]["waiting_decisions"] == 1


def test_an_obvious_item_waits_on_nobody_until_the_user_objects(store):
    s = write(store, invariants=[INV[0]])["summary"]
    assert s["waiting_decisions"] == 0 and s["waiting_invariants"] == 0


def test_a_ruled_item_refuses_rewording_dropping_and_a_new_id(store):
    write(store)
    store.decide(P.USER, "s1", "i-jdg", 1, ruling="agree")
    store.decide(P.USER, "s1", "i-obv", 1, ruling="exclude")
    p = store.get("s1")
    for change in (lambda n: {**n, "title": n["title"] + "!"}, lambda n: {**n, "detail": "other"},
                   lambda n: {**n, "class": "obvious" if n["class"] == "judgment" else "judgment"}):
        inv = [change(n) if n["id"] == "i-jdg" else n for n in p["invariants"]]
        with pytest.raises(P.PlanError, match="already answered invariant i-jdg"):
            write(store, rev=p["revision"], invariants=inv)
    with pytest.raises(P.PlanError, match="already answered invariant i-obv"):
        write(store, rev=p["revision"], invariants=[n for n in p["invariants"] if n["id"] != "i-obv"])
    with pytest.raises(P.PlanError, match="already answered invariant|excluded invariant"):
        write(store, rev=p["revision"], invariants=[{**n, "id": n["id"] + "x"} for n in p["invariants"]])
    with pytest.raises(P.PlanError, match="already answered invariant i-jdg"):
        store.patch("s1", "s1", "i-jdg", title="reworded")
    assert store.get("s1")["invariants"] == p["invariants"]


def test_an_excluded_statement_cannot_come_back_under_another_id(store):
    write(store)
    store.decide(P.USER, "s1", "i-obv", 1, ruling="exclude")
    p = store.get("s1")
    sneaky = [*p["invariants"], {"id": "i-new", "title": "  The public API keeps its   signatures ",
                                 "class": "obvious"}]
    with pytest.raises(P.PlanError, match="excluded invariant i-obv"):
        write(store, rev=p["revision"], invariants=sneaky)
    # a patch toward the excluded statement is refused the same way
    with pytest.raises(P.PlanError, match="excluded invariant i-obv"):
        store.patch("s1", "s1", "i-jdg", title="the public api keeps its signatures")
    # an unrelated new invariant is fine
    ok = write(store, rev=p["revision"], invariants=[*p["invariants"], {"id": "i-two", "title": "other"}])
    assert [n["id"] for n in ok["invariants"]] == ["i-obv", "i-jdg", "i-two"]


def test_reopen_asks_again_and_lets_an_excluded_item_go(store):
    write(store)
    store.decide(P.USER, "s1", "i-obv", 1, ruling="exclude")
    out = store.patch("s1", "s1", "i-obv", reopen="the statement was too broad", title="signatures of exported "
                                                                                       "functions stay")
    n = out["node"]
    assert n["result"] is None and n["previous"]["ruling"] == "exclude" and n["reopened"]["reason"]
    assert n["rev"] == 2
    p = store.get("s1")
    gone = write(store, rev=p["revision"], invariants=[x for x in p["invariants"] if x["id"] != "i-obv"])
    assert [x["id"] for x in gone["invariants"]] == ["i-jdg"]
    with pytest.raises(P.PlanError, match="no settled result"):
        store.patch("s1", "s1", "i-jdg", reopen="x")


def test_leaving_the_sections_out_keeps_them_and_empty_clears_unanswered(store):
    p = write(store)
    kept = store.set("s1", "s1", p["revision"], title="Ship X", steps=[{"id": "s1", "title": "write it"}])
    assert kept["invariants"] == p["invariants"] and kept["stance"] == p["stance"]
    cleared = store.set("s1", "s1", kept["revision"], title="Ship X", invariants=[])
    assert cleared["invariants"] == []


def test_an_answered_invariant_refuses_being_cleared(store):
    p = write(store)
    store.decide(P.USER, "s1", "i-jdg", 1, ruling="agree")
    with pytest.raises(P.PlanError, match="already answered invariant i-jdg"):
        store.set("s1", "s1", p["revision"] + 1, title="Ship X", invariants=[])


def test_an_invariant_id_cannot_be_taken_by_a_step(store):
    p = write(store)
    with pytest.raises(P.PlanError, match="used twice"):
        store.set("s1", "s1", p["revision"], title="Ship X", steps=[{"id": "i-jdg", "title": "clash"}])


def test_the_session_sets_stance_axes_and_levels_are_checked(store):
    p = write(store)
    p = write(store, rev=p["revision"], stance={"risk": {"level": "aggressive", "why": "throwaway tool"}})
    assert p["stance"]["risk"]["level"] == "aggressive" and "exploration" in p["stance"]
    for bad, msg in (({"speed": {"level": "standard", "why": "x"}}, "axis 'speed'"),
                     ({"risk": {"level": "wild", "why": "x"}}, "level is one of"),
                     ({"risk": {"level": "standard", "why": ""}}, "why is required"),
                     ({"risk": "standard"}, "is {level, why}"), (["risk"], "stance is")):
        with pytest.raises(P.PlanError, match=msg):
            write(store, rev=p["revision"], stance=bad)
    # an axis the call leaves out keeps its value
    q = write(store, rev=p["revision"], stance={"refactor": {"level": "aggressive", "why": "clean-up wanted"}})
    assert q["stance"]["risk"] == p["stance"]["risk"] and q["stance"]["refactor"]["rev"] == 2


def test_a_session_rewording_a_level_moves_its_rev_and_keeps_the_old_one(store):
    p = write(store)
    q = write(store, rev=p["revision"], stance={"risk": {"level": "standard", "why": "tests cover it"}})
    ax = q["stance"]["risk"]
    assert (ax["level"], ax["rev"], ax["previous"]["level"]) == ("standard", 2, "conservative")
    # the same level with other grounds moves the rev but records no previous level
    r = write(store, rev=q["revision"], stance={"risk": {"level": "standard", "why": "more grounds"}})
    assert r["stance"]["risk"]["rev"] == 3 and r["stance"]["risk"]["previous"]["level"] == "conservative"


def test_the_user_changes_a_level_and_the_session_cannot_overwrite_it(store):
    p = write(store)
    res = store.set_stance(P.USER, "s1", "risk", 1, level="aggressive", note="go faster")
    ax = res["node"]
    assert (ax["level"], ax["by"], ax["rev"], ax["note"]) == ("aggressive", "user", 2, "go faster")
    assert res["previous"] == {"level": "conservative", "why": "shared daemon", "by": "session"} and res["changed"]
    assert res["plan"]["summary"]["stance"]["risk"] == "aggressive"
    assert res["plan"]["summary"]["waiting"] == p["summary"]["waiting"]      # a stance never waits
    cur = store.get("s1")
    with pytest.raises(P.PlanError, match="the user set stance risk to 'aggressive'"):
        write(store, rev=cur["revision"], stance={"risk": {"level": "standard", "why": "no"}})
    # restating the user's level is fine, with or without new grounds
    ok = write(store, rev=cur["revision"], stance={"risk": {"level": "aggressive", "why": "agreed, user wants it"}})
    assert ok["stance"]["risk"]["by"] == "user" and ok["stance"]["risk"]["level"] == "aggressive"


def test_a_stance_click_on_a_level_the_session_moved_is_refused(store):
    p = write(store)
    write(store, rev=p["revision"], stance={"risk": {"level": "standard", "why": "changed my mind"}})
    with pytest.raises(P.Conflict) as exc:
        store.set_stance(P.USER, "s1", "risk", 1, level="aggressive")
    assert exc.value.current["stance"]["risk"]["rev"] == 2


def test_confirming_the_same_level_pins_it_without_moving_the_rev(store):
    write(store)
    res = store.set_stance(P.USER, "s1", "exploration", 1, level="standard")
    assert res["changed"] is False and res["node"]["by"] == "user" and res["node"]["rev"] == 1


def test_stance_user_checks(store):
    write(store)
    with pytest.raises(P.Forbidden):
        store.set_stance("s1", "s1", "risk", 1, level="standard")
    with pytest.raises(P.PlanError, match="axis"):
        store.set_stance(P.USER, "s1", "speed", 1, level="standard")
    with pytest.raises(P.PlanError, match="level"):
        store.set_stance(P.USER, "s1", "risk", 1, level="wild")
    with pytest.raises(P.PlanError, match="rev is required"):
        store.set_stance(P.USER, "s1", "risk", None, level="standard")
    store.set("s1", "s1", 1, title="t", invariants=[], stance={})
    plain = P.PlanStore(store.path.parent / "other.sqlite3")
    plain.set("s2", "s2", 0, title="t")
    with pytest.raises(P.NotFound, match="no stance on risk"):
        plain.set_stance(P.USER, "s2", "risk", 1, level="standard")
    with pytest.raises(P.NotFound):
        plain.set_stance(P.USER, "nobody", "risk", 1, level="standard")


def test_a_new_round_seals_both_sections_and_opens_empty(store):
    store.new_round("s1", "s1", run="r1", round=1)
    p = write(store, rev=1)
    store.decide(P.USER, "s1", "i-jdg", 1, ruling="agree")
    store.set_stance(P.USER, "s1", "risk", 1, level="aggressive")
    out = store.new_round("s1", "s1", run="r1", round=2)
    assert out["opened"] is True
    fresh = out["plan"]
    assert fresh["invariants"] == [] and fresh["stance"] == {} and fresh["summary"]["invariants"] == 0
    sealed = store.get_round("s1", "r1/1")
    assert [n["id"] for n in sealed["invariants"]] == ["i-obv", "i-jdg"]
    assert node(sealed, "i-jdg")["result"]["ruling"] == "agree"
    assert sealed["stance"]["risk"]["level"] == "aggressive" and sealed["sealed"] is True
    # the old round's agreement does not answer the new round's invariant of the same id
    again = write(store, rev=fresh["revision"])
    assert node(again, "i-jdg")["result"] is None and again["summary"]["waiting_decisions"] == 1
    assert p["revision"] == 2


def test_a_quick_fork_copy_carries_both_sections(store):
    write(store)
    store.decide(P.USER, "s1", "i-jdg", 1, ruling="agree")
    assert store.copy("s1", "s2") is True
    c = store.get("s2")
    assert node(c, "i-jdg")["result"]["ruling"] == "agree" and c["stance"]["risk"]["level"] == "conservative"


def test_a_plan_written_without_the_sections_reads_as_having_none(tmp_path):
    path = tmp_path / "plan.sqlite3"
    store = P.PlanStore(path)
    store.set("s1", "s1", 0, title="old", steps=[{"id": "s1", "title": "x"}])
    with sqlite3.connect(path) as db:      # what a plan stored before the sections looks like
        doc = json.loads(db.execute("SELECT doc FROM plans").fetchone()[0])
        doc.pop("invariants", None)
        doc.pop("stance", None)
        db.execute("UPDATE plans SET doc = ?, revision = revision + 1", (json.dumps(doc),))
    p = store.get("s1")
    assert p["invariants"] == [] and p["stance"] == {}
    assert store.rail()["s1"]["waiting_invariants"] == 0 if "waiting_invariants" in store.rail()["s1"] else True
    q = store.set("s1", "s1", p["revision"], title="old", steps=[{"id": "s1", "title": "x"}])
    assert q["invariants"] == [] and q["stance"] == {}
    # an old summary row (no invariant keys) still reads on the rail
    s = P.summarize({"steps": [], "closure": []})
    assert (s["invariants"], s["waiting_invariants"], s["stance"]) == (0, 0, {})


def test_feedback_reaches_an_invariant_node(store):
    write(store)
    res = store.feedback(P.USER, "s1", text="why this one?", node="i-jdg")
    assert res["node"]["id"] == "i-jdg"


def test_the_start_gate_waits_on_an_unjudged_invariant_until_agreed_or_excluded(store):
    from claude_launcher.gates import plan_waiting as gate
    p = write(store, invariants=[INV[1]], stance=None)
    assert gate.verdict(p["summary"], "start") == gate.WAITING
    p = store.decide(P.USER, "s1", "i-jdg", 1, ruling="revise", note="n")["plan"]
    assert gate.verdict(p["summary"], "start") == gate.WAITING       # revise is not agreement
    p = store.decide(P.USER, "s1", "i-jdg", p["invariants"][0]["rev"], ruling="exclude")["plan"]
    assert gate.verdict(p["summary"], "start") == gate.CLEAR
