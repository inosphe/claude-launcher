"""Context summaries, stage 3 (claunch-5cijd.3): where a session is placed,
the views built from the places, the person's touches, the stack and the
group summaries.

No test reaches a real endpoint: ``jev.system_one`` and ``briefing.call_llm``
are replaced. The ledger is a file under ``tmp_path``; the API tests use the
launcher home of the ``home`` fixture (``tests/conftest.py``).
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import briefing, ctxsum, ctxsum_store, ctxsum_tree, jev
T0 = 1_800_000_000.0
BUNDLE_JSON = json.dumps({"title": "맥락 요약", "common": "세 세션이 맥락 요약 기능을 만든다.",
                          "differences": ["s7341-a: 1단계", "s7341-b: 2단계"]},
                         ensure_ascii=False)


def run(coro):
    return asyncio.run(coro)


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + "+00:00"


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class FakeSession:
    def __init__(self, name, *, issue="", parent=None, orphan_of=None, task="",
                 status="idle", cwd="/repo"):
        self.sdef = SimpleNamespace(name=name, issue=issue, parent=parent,
                                    orphan_of=orphan_of, task=task, cwd=cwd, harness="claude")
        self.status_value = status
        self.last_visited_at = None
        self.last_input_at = None
        self.created_at = None
        self.watching = 0
        self.idle_for = 60.0

    def status(self, threshold=None):
        return self.status_value

    def viewers(self):
        return self.watching

    def idle_since(self):
        return self.idle_for if self.status_value == "idle" else None


class Fleet:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        return self.sessions[name]

    def __getitem__(self, name):
        return self.sessions[name]


def real_fleet():
    """The shape this feature was built in: a parent session on an issue, one
    child per child issue, and a reviewer one child spawned without an issue."""
    return Fleet(
        FakeSession("s7341", issue="claunch-5cijd", task="대화 맥락 요약 기능을 만든다"),
        FakeSession("s7341-a", issue="claunch-5cijd.1", parent="s7341"),
        FakeSession("s7341-b", issue="claunch-5cijd.2", parent="s7341"),
        FakeSession("s7341-c", issue="claunch-5cijd.3", parent="s7341"),
        FakeSession("s7341-b-rev", parent="s7341-b"),
        FakeSession("s29", task="claunch 저장소의 머지를 맡는다"),
    )


@pytest.fixture
def ledger(tmp_path):
    led = ctxsum_store.Ledger(tmp_path / "ledger" / "ctxsum.sqlite")
    yield led
    led.close()


def make_tree(ledger, fleet):
    return ctxsum_tree.Tree(lambda: ledger, fleet.list)


@pytest.fixture
def no_key(monkeypatch):
    monkeypatch.setattr(jev, "resolve_key", lambda cfg: ("", "none"))


@pytest.fixture
def jev_fake(monkeypatch):
    """Jev answers by the group label: ``box["mine"]`` maps a label to
    ``p(mine)``; anything else gets 0.02. Calls are recorded."""
    box = {"mine": {}, "calls": [], "error": None}

    async def system_one(cfg, state, questions, *, key, model=None, feature=None, session=None):
        box["calls"].append({"state": state, "feature": feature, "session": session,
                             "model": model, "questions": questions})
        if box["error"]:
            raise jev.JevError(box["error"])
        p = box["mine"].get(state["group"]["label"], 0.02)
        return {"answers": {"topic": {"choice": "mine" if p >= 0.5 else "not_mine",
                                      "probabilities": {"mine": p, "not_mine": 1 - p}}}}

    monkeypatch.setattr(jev, "resolve_key", lambda cfg: ("sk-test", "env:TYPESAFE_API_KEY"))
    monkeypatch.setattr(jev, "system_one", system_one)
    return box


@pytest.fixture
def llm_fake(monkeypatch):
    box = {"prompts": [], "text": BUNDLE_JSON, "error": None, "configured": True}

    def llm_config(*_a, **_kw):
        return {"endpoint": "http://llm.invalid/v1", "model": "sum-model", "api_key": "k",
                "max_tokens": 512, "params": {}, "provider": "local"} if box["configured"] else {}

    async def call_llm(llm, prompt, **kw):
        box["prompts"].append({**kw, "content": prompt, "prompt": kw.get("system", "") + prompt})
        if box["error"]:
            raise briefing.BriefingError(box["error"])
        return SimpleNamespace(text=box["text"], completion_tokens=7, finish_reason="stop")

    monkeypatch.setattr(briefing, "llm_config", llm_config)
    monkeypatch.setattr(briefing, "call_llm", call_llm)
    return box


def summarize(ledger, name, goal, state="진행 중", now=T0):
    ledger.add_session_summary(name, 1, fmt=1, ok=True, now=now, body=goal,
                               fields={"goal": goal, "state": state, "open": []})


def exchange(ledger, name, seq, *, opener="user", family="", senders=(), at=T0,
             digest="사용자: 고쳐 줘\n에이전트: 고쳤다"):
    segment = ledger.open_segment(name)
    segment_id = segment["id"] if segment else ledger.new_segment(name, "t.jsonl", seq, "", at)
    return ledger.add_exchange(segment_id, name, "t.jsonl", {
        "seq_start": seq, "seq_end": seq + 1, "ts_start": iso(at), "ts_end": iso(at + 5),
        "opener": opener, "family": family, "senders": list(senders), "tools": {},
        "user_chars": 5, "agent_chars": 5, "digest": digest}, noise=False, now=at + 5)


def ask(ledger, name, key, *, kind="gate", at=T0, status="open", answered_by="",
        answered_at=None, author="agent"):
    ledger.upsert_event(name, {
        "kind": kind, "key": key, "ref": key, "author": author, "ts": at,
        "quote": f"{key} 질문", "needs_answer": kind != "thread", "status": status,
        "answered_by": answered_by, "answered_at": answered_at}, now=at)


def ids(nodes):
    return [n["id"] for n in nodes]


def find(nodes, node_id):
    for node in nodes:
        if node["id"] == node_id:
            return node
        hit = find(node["children"], node_id)
        if hit is not None:
            return hit
    return None


def shape(nodes):
    """The forest as nested ``{id: children}`` dicts, sibling order kept."""
    return {n["id"]: shape(n["children"]) for n in nodes}


def view(tree, name="unified", cfg=None, now=T0, **kw):
    return tree.view(name, cfg or {}, now=now, **kw)


# --------------------------------------------------------------------------- #
# settings, ledger
# --------------------------------------------------------------------------- #
def test_the_tree_settings_have_defaults_and_fall_back_when_unreadable():
    assert ctxsum_tree.policy(store.DAEMON_DEFAULTS) == {
        "prune_after": 43200.0, "stack_max": 12, "bundle_min_interval": 600.0,
        "topic_ratio": 9.0, "topic_candidates": 12}
    assert ctxsum_tree.policy({"ctxsum_stack_max": "many", "ctxsum_tree_topic_ratio": 0.2,
                               "ctxsum_tree_prune_after": -5}) == {
        "prune_after": 0.0, "stack_max": 12, "bundle_min_interval": 600.0,
        "topic_ratio": 1.0, "topic_candidates": 12}


def test_a_version_2_ledger_gains_the_tree_tables_and_keeps_its_rows(tmp_path):
    path = tmp_path / "ctxsum.sqlite"
    led = ctxsum_store.Ledger(path)
    exchange(led, "s1", 1)
    led.close()
    db = sqlite3.connect(path)
    for table in ("tree_nodes", "tree_groups", "touches", "stack_entries",
                  "bundle_summaries", "tree_state"):
        db.execute(f"DROP TABLE {table}")
    db.execute("PRAGMA user_version = 2")
    db.commit()
    db.close()

    led = ctxsum_store.Ledger(path)
    try:
        assert led.place("s1", "", "user", now=T0) is True
        assert led.last_exchange("s1")["seq_start"] == 1
    finally:
        led.close()
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == ctxsum_store.SCHEMA_VERSION == 5
    db.close()


def test_a_place_is_filed_once_and_a_move_keeps_what_the_rule_decided(ledger):
    assert ledger.place("a", "g:issue:x", "issue", now=T0, issue="x.1") is True
    assert ledger.place("a", "g:session:p", "spawn", now=T0 + 1) is False
    assert ledger.move("a", "g:user:1", now=T0 + 2) is True
    row = ledger.tree_node("a")
    assert (row["parent"], row["rule"]) == ("g:user:1", "user")
    assert (row["auto_parent"], row["auto_rule"], row["moved_at"]) == ("g:issue:x", "issue", T0 + 2)
    assert ledger.move("unknown", "", now=T0) is False


# --------------------------------------------------------------------------- #
# placement
# --------------------------------------------------------------------------- #
def test_the_issue_rule_comes_before_the_spawn_rule():
    rule = ctxsum_tree.placement_for
    assert rule({"issue": "claunch-5cijd.3", "parent": "s7341"}) == (
        "g:issue:claunch-5cijd", "issue")
    assert rule({"issue": "claunch-5cijd", "parent": "s7341"}) == ("g:session:s7341", "spawn")
    assert rule({"issue": "", "parent": "s7341-b"}) == ("g:session:s7341-b", "spawn")
    assert rule({"issue": "claunch-5cijd", "parent": ""}) is None
    assert rule({"issue": "", "parent": ""}) is None


def test_the_real_shape_is_one_family_under_the_parent_session(ledger, no_key):
    """s7341 holds claunch-5cijd; its children hold .1/.2/.3; a reviewer was
    spawned by one child. The issue group of the children is the parent
    session's group, so the family is one branch."""
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    result = run(tree.tick({}, bundles=False))
    assert result["placed"] == 4 and result["topics"]["judged"] == 0
    rows = {r["session"]: (r["parent"], r["rule"]) for r in ledger.tree_nodes()}
    assert rows == {
        "s7341-a": ("g:issue:claunch-5cijd", "issue"),
        "s7341-b": ("g:issue:claunch-5cijd", "issue"),
        "s7341-c": ("g:issue:claunch-5cijd", "issue"),
        "s7341-b-rev": ("g:session:s7341-b", "spawn"),
    }
    out = view(tree, flatten_groups=False, prune_branches=False)
    assert shape(out["roots"]) == {
        "g:session:s7341": {
            "g:session:s7341-b": {"s:s7341-b": {}, "s:s7341-b-rev": {}},
            "s:s7341": {}, "s:s7341-a": {}, "s:s7341-c": {}},
        "s:s29": {},
    }
    family = out["roots"][0]
    assert (family["anchor"], family["sessions"], family["group_kind"]) == ("s7341", 5, "session")
    assert find(out["roots"], "s:s7341")["anchor"] is True
    assert find(out["roots"], "s:s7341")["via"] == "pending"      # the topic rule has not run
    assert find(out["roots"], "s:s7341-c")["via"] == "issue"
    assert out["counts"] == {"sessions": 6, "groups": 2, "pending": 2, "pruned": 0,
                             "quiet_roots": 0, "quiet_sessions": 0, "live": 6,
                             "unanswered": 0, "last_activity": None, "summarized": 0}


def test_a_place_stays_when_the_session_record_changes(ledger, no_key):
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    fleet["s7341-c"].sdef.issue = "other-1.2"
    fleet["s7341-c"].sdef.parent = "s29"
    assert run(tree.tick({}, bundles=False))["placed"] == 0
    assert ledger.tree_node("s7341-c")["parent"] == "g:issue:claunch-5cijd"
    out = view(tree, flatten_groups=False, prune_branches=False)
    assert "s:s7341-c" in shape(out["roots"])["g:session:s7341"]


def test_children_of_an_issue_nobody_holds_share_an_issue_group(ledger, no_key):
    fleet = Fleet(FakeSession("w1", issue="ep-1.1"), FakeSession("w2", issue="ep-1.2"),
                  FakeSession("w3", issue="ep-1.2.1"))
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    out = view(tree, flatten_groups=False, prune_branches=False)
    # w2 holds ep-1.2, so ep-1.2's group is w2's; that group stands where w2 is.
    assert shape(out["roots"]) == {"g:issue:ep-1": {
        "g:session:w2": {"s:w2": {}, "s:w3": {}}, "s:w1": {}}}
    group = out["roots"][0]
    assert (group["group_kind"], group["issue"], group["label"]) == ("issue", "ep-1", "ep-1")


def test_a_session_whose_spawn_parent_left_keeps_its_group(ledger, no_key):
    fleet = Fleet(FakeSession("c1", parent="gone"), FakeSession("c2", orphan_of="gone"))
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    out = view(tree, flatten_groups=False, prune_branches=False)
    assert shape(out["roots"]) == {"g:session:gone": {"s:c1": {}, "s:c2": {}}}
    assert out["roots"][0]["gone"] is True


def test_a_cycle_in_the_places_is_cut_and_marked(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"))
    tree = make_tree(ledger, fleet)
    ledger.place("a", "g:session:b", "user", now=T0)
    ledger.place("b", "g:session:a", "user", now=T0)
    out = view(tree, flatten_groups=False, prune_branches=False)
    assert out["counts"]["sessions"] == 2
    assert [n["id"] for n in out["roots"] if n.get("cycle_cut")] == ["g:session:a"]


# --------------------------------------------------------------------------- #
# the topic rule
# --------------------------------------------------------------------------- #
def test_jev_places_a_session_in_the_group_it_scores_over_the_threshold(ledger, jev_fake):
    fleet = Fleet(FakeSession("m1", task="맥락 요약 문서를 고친다"),
                  FakeSession("other", task="결제 모듈을 만든다"))
    tree = make_tree(ledger, fleet)
    ledger.new_group("topic", "맥락 요약", created_by="jev", now=T0)
    ledger.new_group("topic", "빌드 속도", created_by="jev", now=T0)
    jev_fake["mine"] = {"맥락 요약": 0.97}
    out = run(tree.place_topics(tree.infos(), {}, T0, limit=1))
    assert out == {"judged": 1, "calls": 2, "joined": 1, "new": 0, "errors": 0}
    row = ledger.tree_node("m1")
    assert (row["parent"], row["rule"]) == ("g:topic:1", "topic")
    assert row["data"]["how"] == "joined"
    assert row["data"]["threshold"] == round(math.log(9.0), 4)
    assert [s["group"] for s in row["data"]["scores"]] == ["g:topic:1", "g:topic:2"]
    call = jev_fake["calls"][0]
    assert (call["feature"], call["session"]) == ("ctxsum_tree", "m1")
    assert call["state"]["session"]["task"] == "맥락 요약 문서를 고친다"
    assert set(call["questions"]["topic"]["criteria"]) == {"mine", "not_mine"}
    assert ledger.tree_node("other") is None                       # the pass's budget


def test_a_session_no_group_takes_starts_its_own(ledger, jev_fake):
    fleet = Fleet(FakeSession("pay", task="결제 모듈을 만든다\n둘째 줄"))
    tree = make_tree(ledger, fleet)
    ledger.new_group("topic", "맥락 요약", created_by="jev", now=T0)
    jev_fake["mine"] = {"맥락 요약": 0.85}            # 0.85/0.15 = 5.7 < 9
    out = run(tree.place_topics(tree.infos(), {}, T0))
    assert (out["new"], out["joined"]) == (1, 0)
    group = ledger.tree_group(ledger.tree_node("pay")["parent"])
    assert (group["id"], group["label"], group["seed"], group["created_by"]) == (
        "g:topic:2", "결제 모듈을 만든다", "pay", "jev")
    # A lower threshold takes the same score.
    fleet.sessions["pay2"] = FakeSession("pay2", task="결제 모듈 테스트")
    jev_fake["mine"] = {"맥락 요약": 0.85}
    run(tree.place_topics(tree.infos(), {"ctxsum_tree_topic_ratio": 5}, T0))
    assert ledger.tree_node("pay2")["parent"] == "g:topic:1"


def test_the_first_topic_session_needs_no_call(ledger, jev_fake):
    tree = make_tree(ledger, Fleet(FakeSession("first", task="무언가를 한다")))
    out = run(tree.place_topics(tree.infos(), {}, T0))
    assert (out["calls"], out["new"]) == (0, 1) and jev_fake["calls"] == []


def test_without_a_key_or_after_an_error_nothing_is_filed_and_it_is_retried(
        ledger, jev_fake, monkeypatch):
    fleet = Fleet(FakeSession("m1", task="맥락 요약"))
    tree = make_tree(ledger, fleet)
    ledger.new_group("topic", "맥락 요약", created_by="jev", now=T0)
    jev_fake["error"] = "boom"
    out = run(tree.place_topics(tree.infos(), {}, T0))
    assert (out["errors"], out["judged"]) == (1, 0) and ledger.tree_node("m1") is None
    assert ledger.state("topic_try:m1")["error"].startswith("jev_error")
    jev_fake["error"] = None
    assert run(tree.place_topics(tree.infos(), {}, T0 + 60))["calls"] == 0     # too soon
    out = run(tree.place_topics(tree.infos(), {}, T0 + ctxsum_tree.TOPIC_RETRY + 1))
    assert out["new"] == 1

    fleet.sessions["m2"] = FakeSession("m2", task="다른 일")
    monkeypatch.setattr(jev, "resolve_key", lambda cfg: ("", "none"))
    out = run(tree.place_topics(tree.infos(), {}, T0 + 5000))
    assert out["errors"] == 1 and ledger.tree_node("m2") is None
    assert ledger.state("topic_try:m2")["error"] == "no_key"
    assert find(view(tree)["roots"], "s:m2")["via"] == "pending"


def test_a_session_with_nothing_to_judge_by_or_already_ended_is_left(ledger, jev_fake):
    fleet = Fleet(FakeSession("blank"), FakeSession("done", task="t", status="exited"))
    tree = make_tree(ledger, fleet)
    out = run(tree.place_topics(tree.infos(), {}, T0))
    assert out["judged"] == 0 and ledger.tree_nodes() == []
    summarize(ledger, "blank", "요약에서 온 목표")
    run(tree.place_topics(tree.infos(), {}, T0))
    assert ledger.tree_group(ledger.tree_node("blank")["parent"])["label"] == "요약에서 온 목표"


# --------------------------------------------------------------------------- #
# moving
# --------------------------------------------------------------------------- #
def test_a_persons_move_wins_and_survives_the_next_pass(ledger, no_key):
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    moved = tree.move("s:s7341-b-rev", "s:s7341", now=T0 + 1)
    assert moved == {"node": "s:s7341-b-rev", "parent": "g:session:s7341"}
    run(tree.tick({}, bundles=False))
    row = ledger.tree_node("s7341-b-rev")
    assert (row["parent"], row["rule"], row["auto_parent"]) == (
        "g:session:s7341", "user", "g:session:s7341-b")
    out = view(tree, flatten_groups=False, prune_branches=False)
    assert "s:s7341-b-rev" in shape(out["roots"])["g:session:s7341"]
    assert find(out["roots"], "s:s7341-b-rev")["via"] == "user"


def test_a_move_into_a_new_group_to_the_top_and_a_rename(ledger, no_key):
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    moved = tree.move("s:s29", None, now=T0, new_group="머지 담당")
    assert moved["parent"] == "g:user:1"
    assert ledger.tree_node("s29")["rule"] == "user"               # it had no place before
    tree.move("s:s7341-a", "g:user:1", now=T0)
    tree.move("s:s7341-c", "root", now=T0)
    assert tree.move("g:user:1", None, now=T0, label="머지") == {"node": "g:user:1", "label": "머지"}
    out = view(tree, flatten_groups=False, prune_branches=False)
    assert shape(out["roots"])["g:user:1"] == {"s:s29": {}, "s:s7341-a": {}}
    assert "s:s7341-c" in shape(out["roots"])
    assert find(out["roots"], "g:user:1")["label"] == "머지"
    # A stored group moves too, under a session's group.
    tree.move("g:user:1", "s:s7341", now=T0)
    out = view(tree, flatten_groups=False, prune_branches=False)
    assert "g:user:1" in shape(out["roots"])["g:session:s7341"]


def test_a_move_that_would_close_a_cycle_or_names_nothing_is_refused(ledger, no_key):
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    for node, parent, status in (
            ("s:s7341", "s:s7341-b-rev", 400),        # into its own branch
            ("s:s7341", "s:s7341", 400),
            ("s:nobody", "root", 404),
            ("s:s29", "g:user:9", 404),
            ("s:s29", "s:nobody", 404),
            ("s:s29", "g:noissue", 400),
            ("g:noissue", "root", 404)):
        with pytest.raises(ctxsum_tree.TreeError) as err:
            tree.move(node, parent, now=T0)
        assert err.value.status == status, (node, parent)
    with pytest.raises(ctxsum_tree.TreeError):
        tree.move("s:s29", None, now=T0)
    assert ledger.tree_node("s29") is None and ledger.tree_node("s7341") is None


# --------------------------------------------------------------------------- #
# the other views
# --------------------------------------------------------------------------- #
def test_the_spawn_view_follows_the_spawn_parents_only(ledger, no_key):
    tree = make_tree(ledger, real_fleet())
    tree.move("s:s7341-c", "root", now=T0)                         # the unified view's business
    out = view(tree, "spawn", flatten_groups=False, prune_branches=False)
    assert shape(out["roots"]) == {
        "g:session:s7341": {
            "g:session:s7341-b": {"s:s7341-b": {}, "s:s7341-b-rev": {}},
            "s:s7341": {}, "s:s7341-a": {}, "s:s7341-c": {}},
        "s:s29": {},
    }
    assert ledger.tree_node("s7341-a") is None                     # computed, not stored


def test_the_issue_view_follows_the_issue_ids_only(ledger, no_key):
    tree = make_tree(ledger, real_fleet())
    out = view(tree, "issue", flatten_groups=False, prune_branches=False)
    assert shape(out["roots"]) == {
        "g:issue:claunch-5cijd": {
            "g:issue:claunch-5cijd.1": {"s:s7341-a": {}},
            "g:issue:claunch-5cijd.2": {"s:s7341-b": {}},
            "g:issue:claunch-5cijd.3": {"s:s7341-c": {}},
            "s:s7341": {}},
        "g:noissue": {"s:s29": {}, "s:s7341-b-rev": {}},
    }
    flat = view(tree, "issue", prune_branches=False)
    child = find(flat["roots"], "s:s7341-a")
    assert [m["id"] for m in child["merged"]] == ["g:issue:claunch-5cijd.1"]
    with pytest.raises(ctxsum_tree.TreeError):
        view(tree, "sideways")


# --------------------------------------------------------------------------- #
# flattening, pruning
# --------------------------------------------------------------------------- #
def test_a_one_child_group_is_merged_into_its_child_at_read_time(ledger, no_key):
    fleet = Fleet(FakeSession("p"), FakeSession("c", parent="p"), FakeSession("g", parent="c"))
    del fleet.sessions["p"]
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    full = view(tree, flatten_groups=False, prune_branches=False)
    assert shape(full["roots"]) == {"g:session:p": {"g:session:c": {"s:c": {}, "s:g": {}}}}
    flat = view(tree, prune_branches=False)
    assert shape(flat["roots"]) == {"g:session:c": {"s:c": {}, "s:g": {}}}
    assert [m["id"] for m in flat["roots"][0]["merged"]] == ["g:session:p"]
    assert flat["roots"][0]["merged"][0]["anchor"] == "p"
    assert len(ledger.tree_nodes()) == 2                           # the ledger keeps both places


def test_an_old_branch_is_folded_and_kept_when_something_waits(ledger, no_key):
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    ledger.add_touch("s7341-c", "open", "r1", T0, now=T0)
    ledger.add_touch("s7341-b", "open", "r1", T0 - 50000, now=T0)
    ask(ledger, "s7341-b-rev", "g1")
    out = view(tree, now=T0 + 100)
    family = out["roots"][0]
    assert family["id"] == "g:session:s7341" and family["pruned"] is False
    branch = find(out["roots"], "g:session:s7341-b")               # a question waits inside
    assert branch["pruned"] is False and branch["unanswered"] == 1
    assert out["counts"]["pruned"] == 0
    # Answered: the inner branch was last touched 50000 s ago and folds; the
    # family around it was touched a moment ago and stays open.
    ask(ledger, "s7341-b-rev", "g1", status="answered", answered_by="session")
    out = view(tree, now=T0 + 100)
    branch = find(out["roots"], "g:session:s7341-b")
    assert branch["pruned"] is True and branch["children"] == [] and branch["sessions"] == 2
    assert out["roots"][0]["pruned"] is False and out["counts"]["pruned"] == 1
    assert view(tree, now=T0 + 100, prune_branches=False)["counts"]["pruned"] == 0
    # The whole family folds to one line once nothing in it is recent or waiting.
    late = view(tree, now=T0 + 50000)
    assert late["roots"][0]["pruned"] is True and late["roots"][0]["children"] == []
    assert late["roots"][0]["sessions"] == 5


def test_a_branch_nothing_is_known_of_is_not_folded(ledger, no_key):
    """claunch-5cijd.7: an empty ledger says nothing about a branch's age.
    The first screen of a daemon that never ran the feature shows the live
    families open."""
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False, llm=False))
    assert ledger.last_touches() == {}
    out = view(tree, now=T0)
    assert out["counts"]["pruned"] == 0
    assert shape(out["roots"])["g:session:s7341"]["g:session:s7341-b"] == {
        "s:s7341-b": {}, "s:s7341-b-rev": {}}


def test_a_branch_folds_by_the_session_records_when_no_touch_is_on_file(ledger, no_key):
    """With no touch on file a branch's age is read off the session records:
    the last input or visit, else the creation time. A busy session keeps
    its branch open however old the stamps are."""
    fleet = Fleet(FakeSession("p"), FakeSession("p-a", parent="p"),
                  FakeSession("q"), FakeSession("q-a", parent="q"),
                  FakeSession("r"), FakeSession("r-a", parent="r"),
                  FakeSession("w"), FakeSession("w-a", parent="w", status="busy"))
    for name, attr, at in (("p", "created_at", T0 - 90000), ("p-a", "created_at", T0 - 90000),
                           ("q", "created_at", T0 - 90000), ("q-a", "created_at", T0 - 90000),
                           ("q-a", "last_input_at", T0 - 60),
                           ("r", "created_at", T0 - 90000), ("r-a", "created_at", T0 - 30),
                           ("w", "created_at", T0 - 90000), ("w-a", "created_at", T0 - 90000)):
        setattr(fleet[name], attr, iso(at))
    tree = make_tree(ledger, fleet)
    ledger.place("p-a", "g:session:p", "spawn", now=T0)
    ledger.place("q-a", "g:session:q", "spawn", now=T0)
    ledger.place("r-a", "g:session:r", "spawn", now=T0)
    ledger.place("w-a", "g:session:w", "spawn", now=T0)
    out = view(tree, now=T0)
    folded = {n["id"]: n["pruned"] for n in out["roots"]}
    assert folded == {"g:session:q": False,     # typed into a minute ago
                      "g:session:r": False,     # a session made 30 s ago
                      "g:session:p": True,      # everything in it is a day old
                      "g:session:w": False}     # a session in it is busy
    assert out["counts"]["pruned"] == 1


def test_a_session_on_the_stack_is_not_folded(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("a-1", parent="a"),
                  FakeSession("b"), FakeSession("b-1", parent="b"))
    tree = make_tree(ledger, fleet)
    for name in ("a", "a-1", "b", "b-1"):
        fleet[name].created_at = iso(T0 - 90000)
    ledger.place("a-1", "g:session:a", "spawn", now=T0)
    ledger.place("b-1", "g:session:b", "spawn", now=T0)
    ledger.push_stack("a", T0 - 90000, now=T0)
    out = view(tree, now=T0)
    assert find(out["roots"], "g:session:a")["pruned"] is False
    # the stack is not shown (claunch-5cijd.10): the node carries no mark of it
    assert "in_stack" not in find(out["roots"], "s:a")
    assert find(out["roots"], "g:session:b")["pruned"] is True


def test_siblings_without_a_touch_are_ordered_by_the_records_then_by_number(ledger, no_key):
    """claunch-5cijd.7 R3. As text ``s1035`` sorts before ``s29``."""
    fleet = Fleet(FakeSession("s29"), FakeSession("s1035"), FakeSession("s4"),
                  FakeSession("s300"), FakeSession("s7"), FakeSession("s8"))
    fleet["s300"].last_input_at = iso(T0 - 500)
    fleet["s7"].last_visited_at = iso(T0 - 100)
    fleet["s8"].created_at = iso(T0 - 9000)
    tree = make_tree(ledger, fleet)
    ledger.add_touch("s4", "open", "r1", T0 - 300, now=T0)
    out = view(tree, now=T0)
    assert [n["id"] for n in out["roots"]] == [
        "s:s7", "s:s4", "s:s300",       # visited 100 s ago, touched 300, typed 500
        "s:s8",                         # no stamp: by its creation time
        "s:s29", "s:s1035"]             # nothing at all: 29 before 1035
    by = {n["id"]: n for n in out["roots"]}
    assert by["s:s7"]["touched_at"] is None and by["s:s7"]["recent_at"] == T0 - 100
    assert by["s:s4"]["recent_at"] == T0 - 300 == by["s:s4"]["touched_at"]
    assert by["s:s8"]["recent_at"] is None and by["s:s8"]["created_at"] == T0 - 9000


def test_a_touched_session_comes_before_one_made_just_now(ledger, no_key):
    """claunch-5cijd.10 R3 (the person's 「사용한 순서로 최상단에 배열」):
    the order is last use. A session visited ten minutes ago goes before
    one spawned a minute ago that nobody touched; the untouched ones follow,
    newest creation first. (It replaces REVIEW NOTE(s7341, 14:39 UTC), where
    the creation time counted as a use.)"""
    fleet = Fleet(FakeSession("old"), FakeSession("new"), FakeSession("bare"),
                  FakeSession("older"))
    fleet["old"].created_at = iso(T0 - 86400)
    fleet["old"].last_visited_at = iso(T0 - 600)
    fleet["new"].created_at = iso(T0 - 60)
    fleet["older"].created_at = iso(T0 - 3600)
    tree = make_tree(ledger, fleet)
    out = view(tree, now=T0)
    assert [n["id"] for n in out["roots"]] == ["s:old", "s:new", "s:older", "s:bare"]
    by = {n["id"]: n for n in out["roots"]}
    assert by["s:new"]["recent_at"] is None and "sort_at" not in by["s:new"]
    assert by["s:old"]["recent_at"] == T0 - 600
    # the flat list holds what was touched, typed into or visited; a live
    # session with nothing on file waits apart, newest first (REVIEW NOTE 3)
    assert [n["session"] for n in out["recent"]] == ["old"]
    assert [n["session"] for n in out["fresh"]] == ["new", "older", "bare"]


def test_a_task_that_only_names_its_issue_gives_way_to_the_issue_title(ledger, no_key):
    """REVIEW NOTE 2, A2: the daemon opens an issue-backed session with the
    task ``issue: <id>``; that line is not shown, the issue's title is."""
    fleet = real_fleet()
    fleet["s7341"].sdef.task = "issue: claunch-5cijd"
    fleet["s7341-a"].sdef.task = "issue: claunch-5cijd.1\n원장 형식을 정한다"
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False, llm=False))
    tree._titles = {"claunch-5cijd": "대화 맥락 요약"}
    out = view(tree, now=T0, flatten_groups=False)
    assert find(out["roots"], "s:s7341")["task"] == ""
    assert find(out["roots"], "s:s7341-a")["task"] == "원장 형식을 정한다"
    # no goal, no task line: the group is named by the issue's title
    assert find(out["roots"], "g:session:s7341")["label"] == "대화 맥락 요약"


def test_a_view_carries_its_sessions_as_one_latest_first_list(ledger, no_key):
    """claunch-5cijd.7 R4: ``recent`` is flat, ignores folding and the quiet
    filter's shape, and carries what the page draws without another read."""
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False, llm=False))
    for i, name in enumerate(("s7341-b-rev", "s29", "s7341-a")):
        ledger.add_touch(name, "open", "r1", T0 - 1000 * (i + 1), now=T0)
    ledger.add_touch("s29", "panel", "r2", T0 - 2500, now=T0)
    summarize(ledger, "s29", "머지를 맡는다")
    out = view(tree, now=T0 + 90000)                        # the family is folded by now
    assert out["roots"][0]["pruned"] is True
    assert [n["session"] for n in out["recent"]] == ["s7341-b-rev", "s29", "s7341-a"]
    top = out["recent"][1]
    assert top["summary"]["goal"] == "머지를 맡는다" and top["children"] == []
    assert top["task"] == "claunch 저장소의 머지를 맡는다" and top["touches"] == 2
    assert "_rev" not in top
    assert out["counts"]["last_activity"] == T0 - 1000 and out["counts"]["summarized"] == 1
    assert [n["session"] for n in view(tree, now=T0, recent_limit=1)["recent"]] == ["s7341-b-rev"]
    assert view(tree, now=T0, recent_limit=0)["recent"] == []


def test_a_group_and_a_session_fall_back_to_the_task_when_there_is_no_summary(ledger, no_key):
    """claunch-5cijd.7 R6."""
    fleet = real_fleet()
    fleet["s7341"].sdef.task = "\n  대화 맥락 요약 기능을 만든다\n둘째 줄"
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False, llm=False))
    out = view(tree, now=T0, flatten_groups=False)
    family = out["roots"][0]
    assert family["label"] == "대화 맥락 요약 기능을 만든다"
    assert find(out["roots"], "s:s7341")["task"] == "대화 맥락 요약 기능을 만든다"
    assert family["summarized"] == 0
    summarize(ledger, "s7341", "요약된 목표")
    summarize(ledger, "s7341-a", "1단계")
    family = view(tree, now=T0, flatten_groups=False)["roots"][0]
    assert family["label"] == "요약된 목표" and family["summarized"] == 2


def test_a_row_says_why_its_summary_is_missing_or_behind(ledger, no_key):
    """claunch-5cijd.7: right after the setting is turned on some sessions
    have a summary, some were deferred by the budget and some failed."""
    fleet = Fleet(FakeSession("ok"), FakeSession("late"), FakeSession("broke"),
                  FakeSession("mended"), FakeSession("none"))
    tree = make_tree(ledger, fleet)
    summarize(ledger, "ok", "요약 있음")
    ledger.set_state(ctxsum_store.DEFERRED_PREFIX + "late", {"at": T0 - 5}, T0)
    seg = ledger.new_segment("broke", "t", 1, "", T0)
    ledger.add_segment_summary(seg, "broke", fmt=1, ok=False, now=T0 - 3,
                               error="timeout after 60s")
    summarize(ledger, "mended", "다시 됨")
    ledger.add_session_summary("mended", 1, fmt=1, ok=False, now=T0 - 100, error="old")
    ledger.add_session_summary("mended", 1, fmt=1, ok=True, now=T0, fields={"goal": "다시 됨"})
    states = {n["session"]: n["summary_state"] for n in view(tree, now=T0)["roots"]}
    assert states["ok"] is None and states["none"] is None and states["mended"] is None
    assert states["late"] == {"state": "deferred", "error": "budget_exceeded", "at": T0 - 5}
    assert states["broke"] == {"state": "failed", "error": "timeout after 60s",
                               "at": T0 - 3, "stage": "segment"}


def test_the_pass_without_llm_places_touches_and_stacks_and_calls_nothing(
        ledger, jev_fake, llm_fake):
    """claunch-5cijd.7 R1: with the setting off the pass still places by the
    issue and spawn rules, files the touches and keeps the stack. It asks
    Jev nothing and writes no group summary."""
    fleet, tree = family(ledger)                  # its own pass asked Jev: start from here
    jev_fake["calls"].clear()
    fleet.sessions["loose"] = FakeSession("loose", task="혼자 하는 일")
    fleet["s7341-a"].last_input_at = iso(T0 - 600)
    fleet["s7341-c"].last_input_at = iso(T0 - 60)
    ledger.new_group("topic", "맥락 요약", created_by="jev", now=T0)
    out = run(tree.tick({}, llm=False))
    assert out["topics"] is None and "bundles" not in out
    # typed into s7341-a, then into s7341-c: the first is a place to go back to
    assert out["touches"] == 2 and out["stack"]["pushed"] == 1
    assert jev_fake["calls"] == [] and llm_fake["prompts"] == []
    assert ledger.tree_node("loose") is None                  # the topic rule did not run
    assert ledger.state("topic_try:loose") is None
    assert ledger.state("focus")["session"] == "s7341-c"
    assert [e["session"] for e in ledger.stack()] == ["s7341-a"]
    fleet["s7341-a"].last_input_at = iso(T0 + 100)
    out = run(tree.tick({}, llm=False))
    assert out["touches"] == 1 and out["stack"]["pushed"] == 1
    assert [e["session"] for e in ledger.stack()] == ["s7341-c"]
    assert jev_fake["calls"] == [] and llm_fake["prompts"] == []
    # the same stamps again file nothing and are not even sent to the ledger
    sent = []
    real = ledger.add_touches
    ledger.add_touches = lambda rows, now: sent.append(list(rows)) or real(rows, now=now)
    assert run(tree.tick({}, llm=False))["touches"] == 0
    assert sent == [[]]


def test_the_clock_runs_the_tree_pass_with_the_setting_off_and_no_llm(home):
    """claunch-5cijd.7 R1, at the clock: off, the tree pass still starts and
    is told to leave the LLM and Jev out; no turn is summarized."""
    calls = []

    class Pass:
        async def tick(self, cfg, *, llm):
            calls.append(llm)

    class Summarizer:
        ledger = None

        def process(self, *a, **kw):
            raise AssertionError("no summary while the setting is off")

    fleet = Fleet(FakeSession("a", status="busy"))

    async def scenario():
        clock = ctxsum.ContextSummaryClock(fleet, Summarizer(), tree=Pass(), tree_poll=0.0)
        await clock.tick()
        await asyncio.gather(*clock._jobs)
        fleet["a"].status_value = "idle"
        await clock.tick()
        await asyncio.gather(*clock._jobs)
    assert not store.daemon_config().get("ctxsum")
    run(scenario())
    assert calls == [False, False]


def ended_fleet():
    """One live family, one family that ended, and loose ended sessions."""
    return Fleet(
        FakeSession("live"), FakeSession("live-a", parent="live", status="exited"),
        FakeSession("live-b", parent="live", status="exited"),
        FakeSession("live-c", parent="live"),
        FakeSession("old", status="exited"), FakeSession("old-a", parent="old", status="exited"),
        FakeSession("old-b", parent="old", status="exited"),
        FakeSession("lone", status="exited"), FakeSession("asked", status="exited"),
        FakeSession("seen", status="exited"), FakeSession("kept", status="exited"),
    )


def test_an_ended_branch_nothing_points_at_is_left_out_and_counted(ledger, no_key):
    tree = make_tree(ledger, ended_fleet())
    run(tree.tick({}, bundles=False))
    ask(ledger, "asked", "g1")                                     # a question still waits
    ledger.add_touch("seen", "open", "r1", T0 - 100, now=T0)       # touched inside the window
    ledger.push_stack("kept", T0 - 90000, now=T0)                  # on the stack
    ledger.add_touch("lone", "open", "r1", T0 - 90000, now=T0)     # touched, but long ago
    out = view(tree, now=T0, prune_branches=False)
    assert sorted(ids(out["roots"])) == ["g:session:live", "s:asked", "s:kept", "s:seen"]
    assert out["counts"]["quiet_roots"] == 2                       # g:session:old, s:lone
    assert out["counts"]["quiet_sessions"] == 6                    # 3 + 1, and 2 inside 'live'
    assert out["counts"]["sessions"] == 11 and out["settings"]["quiet"] is False
    family = out["roots"][[r["id"] for r in out["roots"]].index("g:session:live")]
    assert ids(family["children"]) == ["s:live", "s:live-c"] or \
        sorted(ids(family["children"])) == ["s:live", "s:live-c"]
    assert family["quiet"] == {"nodes": 2, "sessions": 2} and family["sessions"] == 4
    assert "quiet" not in find(out["roots"], "s:seen")

    everything = view(tree, now=T0, prune_branches=False, quiet=True)
    assert len(everything["roots"]) == 6 and everything["settings"]["quiet"] is True
    assert everything["counts"]["quiet_roots"] == 0 == everything["counts"]["quiet_sessions"]
    assert find(everything["roots"], "s:old-a")["ended"] is True
    assert find(everything["roots"], "g:session:old")["ended"] is True
    assert find(everything["roots"], "g:session:live")["ended"] is False
    assert "quiet" not in find(everything["roots"], "g:session:live")
    assert len(ledger.tree_nodes()) == 5                           # the ledger keeps every place


def test_a_session_the_manager_no_longer_holds_counts_as_ended(ledger, no_key):
    fleet = Fleet(FakeSession("p"), FakeSession("c", parent="p"), FakeSession("d", parent="p"),
                  FakeSession("live"))
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    for name in ("p", "c", "d"):
        del fleet.sessions[name]
    for name in ("c", "d"):                                        # the ledger still knows them
        ledger.add_touch(name, "open", "r1", T0 - 90000, now=T0)
    out = view(tree, now=T0)
    assert ids(out["roots"]) == ["s:live"]
    assert out["counts"]["quiet_roots"] == 1 and out["counts"]["quiet_sessions"] == 2
    everything = view(tree, now=T0, quiet=True, prune_branches=False)
    assert find(everything["roots"], "s:c")["status"] == "gone"


def test_the_other_views_leave_out_the_same_branches(ledger, no_key):
    fleet = Fleet(
        FakeSession("a", issue="claunch-x.1", status="exited"),
        FakeSession("b", issue="claunch-x.2"),
        FakeSession("n1", status="exited"), FakeSession("n2", status="exited"),
        FakeSession("n3"), FakeSession("k", parent="n1", status="exited"),
    )
    tree = make_tree(ledger, fleet)
    issue = view(tree, "issue", now=T0, prune_branches=False, flatten_groups=False)
    none = find(issue["roots"], "g:noissue")
    assert ids(none["children"]) == ["s:n3"] and none["quiet"] == {"nodes": 3, "sessions": 3}
    parent = find(issue["roots"], "g:issue:claunch-x")
    assert ids(parent["children"]) == ["g:issue:claunch-x.2"]
    assert parent["quiet"] == {"nodes": 1, "sessions": 1}
    assert issue["counts"]["quiet_roots"] == 0 and issue["counts"]["quiet_sessions"] == 4
    spawn = view(tree, "spawn", now=T0, prune_branches=False)
    assert sorted(ids(spawn["roots"])) == ["s:b", "s:n3"]
    assert spawn["counts"]["quiet_roots"] == 3 and spawn["counts"]["quiet_sessions"] == 4
    assert len(view(tree, "spawn", now=T0, quiet=True)["roots"]) == 5


def test_with_no_fold_window_any_touch_keeps_an_ended_session(ledger, no_key):
    tree = make_tree(ledger, Fleet(FakeSession("a", status="exited"),
                                   FakeSession("b", status="exited")))
    ledger.add_touch("a", "open", "r1", T0 - 900000, now=T0)
    out = view(tree, cfg={"ctxsum_tree_prune_after": 0}, now=T0)
    assert ids(out["roots"]) == ["s:a"] and out["counts"]["quiet_sessions"] == 1


def test_with_no_fold_window_nothing_is_folded(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c", parent="a"))
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    ledger.add_touch("c", "open", "r1", T0 - 10, now=T0)
    out = view(tree, cfg={"ctxsum_tree_prune_after": 0}, now=T0)
    assert out["counts"]["pruned"] == 0
    assert out["settings"]["prune"] is True and out["settings"]["prune_after"] == 0.0
    family = find(out["roots"], "g:session:a")                     # 'a' was never touched
    assert sorted(ids(family["children"])) == ["s:a", "s:c"]
    assert all(n["pruned"] is False for n in (family, *family["children"], find(out["roots"], "s:b")))
    assert view(tree, now=T0 + 90000)["counts"]["pruned"] > 0      # the default window folds


# --------------------------------------------------------------------------- #
# the session snapshot
# --------------------------------------------------------------------------- #
def test_the_session_list_is_read_on_the_loop_thread_only(ledger, no_key, llm_fake):
    import threading
    fleet = real_fleet()
    seen = []
    plain = fleet.list

    def listed():
        seen.append(threading.current_thread() is threading.main_thread())
        return plain()

    tree = ctxsum_tree.Tree(lambda: ledger, listed)

    async def scenario():
        await tree.tick({})
        await tree.refresh_bundles({}, T0)
        with pytest.raises(ctxsum_tree.TreeError):
            await tree.bundle("unified", "g:nothing")
    run(scenario())
    assert seen and all(seen)
    # The ledger work takes the snapshot it is handed and reads no session.
    infos = tree.infos()
    del seen[:]
    tree.view("unified", {}, now=T0, infos=infos)
    tree.touch("s29", "open", T0, {}, T0, infos)
    tree.move("s:s29", "", now=T0, infos=infos)
    assert seen == []


def test_a_session_list_that_cannot_be_read_gives_an_empty_snapshot(ledger, no_key):
    def broken():
        raise RuntimeError("dictionary changed size during iteration")

    tree = ctxsum_tree.Tree(lambda: ledger, broken)
    assert tree.infos() == {}
    assert run(tree.tick({}, bundles=False))["placed"] == 0
    assert view(tree)["roots"] == []


# --------------------------------------------------------------------------- #
# touches
# --------------------------------------------------------------------------- #
def test_only_a_persons_actions_are_touches(ledger, no_key):
    fleet = Fleet(FakeSession("s1"), FakeSession("s2"))
    tree = make_tree(ledger, fleet)
    exchange(ledger, "s1", 1, opener="user", at=T0)
    exchange(ledger, "s1", 3, opener="delivery", family="mesh", senders=["s9"], at=T0 + 10)
    exchange(ledger, "s1", 5, opener="delivery", family="task", senders=["user"], at=T0 + 20)
    exchange(ledger, "s1", 7, opener="delivery", family="task", senders=["s7341"], at=T0 + 30)
    ask(ledger, "s1", "th-1/m1", kind="thread", author="user", at=T0 + 40)
    ask(ledger, "s1", "th-1/m2", kind="thread", author="agent", at=T0 + 41)
    ask(ledger, "s1", "d1", kind="plan", status="answered", answered_by="user",
        answered_at=T0 + 50)
    ask(ledger, "s1", "d2", kind="plan", status="answered", answered_by="agent",
        answered_at=T0 + 51)                                       # the session's own default
    ask(ledger, "s2", "g1", kind="gate", status="answered", answered_by="session",
        answered_at=T0 + 52)                                       # another session answered
    ask(ledger, "s2", "g2", kind="gate", status="open")
    assert tree.derive_touches(tree.infos(), T0 + 100) == 4
    got = sorted((t["kind"], t["at"]) for t in ledger.touches("s1"))
    assert got == [("answer", T0 + 50), ("input", T0), ("input", T0 + 20), ("thread", T0 + 40)]
    assert ledger.touches("s2") == []
    assert tree.derive_touches(tree.infos(), T0 + 200) == 0        # once each
    # An answer that arrives later is read at the next pass.
    ledger.upsert_event("s2", {"kind": "gate", "key": "g2", "ref": "g2", "author": "agent",
                               "quote": "g2 질문", "needs_answer": True, "status": "answered",
                               "answered_by": "user", "answered_at": T0 + 300}, now=T0 + 301)
    assert tree.derive_touches(tree.infos(), T0 + 400) == 1
    assert ledger.last_touches()["s2"] == {"at": T0 + 300, "kind": "answer"}


def test_the_records_visit_and_input_stamps_are_touches(ledger, no_key):
    fleet = Fleet(FakeSession("s1"), FakeSession("s2"))
    tree = make_tree(ledger, fleet)
    fleet["s1"].last_visited_at, fleet["s1"].watching = iso(T0), 1
    fleet["s2"].last_visited_at = iso(T0 + 5)                      # nobody watching: closing edge
    fleet["s2"].last_input_at = iso(T0 + 3)
    assert tree.derive_touches(tree.infos(), T0 + 10) == 3
    assert tree.derive_touches(tree.infos(), T0 + 20) == 0         # the same stamps
    by = {(t["session"], t["kind"]): t for t in ledger.touches_after(0)}
    assert by[("s1", "visit")]["focus"] == 1 and by[("s2", "visit")]["focus"] == 0
    assert by[("s2", "input")]["at"] == T0 + 3
    assert ledger.last_touches()["s2"]["at"] == T0 + 5             # the closing edge still orders


def test_a_groups_touch_is_its_latest_descendants_and_orders_the_siblings(ledger, no_key):
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    ledger.add_touch("s7341-a", "open", "r", T0 + 10, now=T0)
    ledger.add_touch("s7341-b-rev", "open", "r", T0 + 30, now=T0)
    ledger.add_touch("s29", "open", "r", T0 + 20, now=T0)
    out = view(tree, flatten_groups=False, prune_branches=False, now=T0 + 40)
    assert ids(out["roots"]) == ["g:session:s7341", "s:s29"]
    family = out["roots"][0]
    assert family["touched_at"] == T0 + 30                         # from two levels down
    assert ids(family["children"]) == [
        "g:session:s7341-b", "s:s7341-a", "s:s7341", "s:s7341-c"]  # untouched last, by id
    assert ids(family["children"][0]["children"]) == ["s:s7341-b-rev", "s:s7341-b"]
    ledger.add_touch("s29", "open", "r2", T0 + 35, now=T0)
    assert ids(view(tree, now=T0 + 40)["roots"]) == ["s:s29", "g:session:s7341"]


# --------------------------------------------------------------------------- #
# the stack
# --------------------------------------------------------------------------- #
def stack_names(ledger):
    return [e["session"] for e in ledger.stack()]


def prime(tree, at=T0 - 100000):
    """The ledger's first stack pass, run before the touches a test files:
    touches older than it are history and are not stacked (claunch-5cijd.9)."""
    tree.advance_stack(tree.infos(), {}, at)


def test_the_first_pass_sets_the_focus_and_stacks_nothing(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c"), FakeSession("d"))
    tree = make_tree(ledger, fleet)
    for i, name in enumerate("abc"):
        ledger.add_touch(name, "input", f"h{i}", T0 + 10 * i, now=T0)
    out = tree.advance_stack(tree.infos(), {}, T0 + 100)
    assert out == {"pushed": 0, "removed": {}} and ledger.stack() == []
    assert ledger.state("focus") == {"session": "c", "at": T0 + 20}
    assert ledger.state("stack_since") == T0 + 100
    # A history exchange a later pass files: it moves the focus when it is the
    # latest, and stacks nothing either way.
    ledger.add_touch("d", "input", "h3", T0 + 50, now=T0 + 150)
    ledger.add_touch("a", "input", "h4", T0 + 5, now=T0 + 150)
    assert tree.advance_stack(tree.infos(), {}, T0 + 160)["pushed"] == 0
    assert ledger.stack() == [] and ledger.state("focus") == {"session": "d", "at": T0 + 50}
    assert ledger.state("stack_since") == T0 + 100
    # After it, leaving a session stacks it as before.
    ledger.add_touch("a", "open", "1", T0 + 200, now=T0 + 200)
    assert tree.advance_stack(tree.infos(), {}, T0 + 201)["pushed"] == 1
    entry = ledger.stack()[0]
    assert (entry["session"], entry["stopped_at"], entry["left_for"]) == ("d", T0 + 50, "a")


def test_the_first_pass_of_the_whole_tick_leaves_the_stack_empty(ledger, no_key):
    # the pass reads the clock: the history is placed before it
    past = time.time() - 3600
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c"))
    fleet["a"].last_input_at = iso(past + 10)
    fleet["b"].last_visited_at = iso(past + 20)
    fleet["b"].watching = 1
    exchange(ledger, "c", 1, at=past + 30)
    tree = make_tree(ledger, fleet)
    out = run(tree.tick({}, bundles=False, llm=False))
    assert out["touches"] == 3
    assert out["stack"] == {"pushed": 0, "removed": {}} and ledger.stack() == []
    assert ledger.state("focus")["session"] == "c"
    assert tree.stack_view()["entries"] == []


def test_an_empty_left_for_comes_from_a_touch_filed_late(ledger, no_key):
    """claunch-5cijd.9 R3: the late-touch branch is the one path that stacks
    an entry with ``left_for == ""``; history no longer reaches it."""
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c"), FakeSession("h"))
    tree = make_tree(ledger, fleet)
    prime(tree, T0)
    ledger.add_touch("a", "open", "1", T0 + 10, now=T0 + 10)
    ledger.add_touch("b", "open", "2", T0 + 30, now=T0 + 30)
    tree.advance_stack(tree.infos(), {}, T0 + 31)
    ledger.add_touch("c", "input", "x1", T0 + 25, now=T0 + 60)     # typed before b, read later
    ledger.add_touch("h", "input", "x0", T0 - 500, now=T0 + 60)    # older than the first pass
    tree.advance_stack(tree.infos(), {}, T0 + 61)
    assert {e["session"]: e["left_for"] for e in ledger.stack()} == {"a": "b", "c": ""}


def test_a_session_with_no_summary_task_or_issue_carries_its_briefing(ledger, no_key,
                                                                      monkeypatch):
    lines = {"a": {"one_line": "머지 큐를 정리한다", "state": ""}, "b": None}
    seen = []

    def digest(name):
        seen.append(name)
        return lines.get(name)
    monkeypatch.setattr(briefing, "digest", digest)
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c", task="원장 형식을 정한다"))
    tree = make_tree(ledger, fleet)
    out = view(tree)
    assert {n: find(out["roots"], "s:" + n)["briefing"] for n in "abc"} == {
        "a": "머지 큐를 정리한다", "b": "", "c": ""}
    assert sorted(set(seen)) == ["a", "b", "c"]

    def broken(name):
        raise OSError("cache unreadable")
    monkeypatch.setattr(briefing, "digest", broken)
    assert find(view(tree)["roots"], "s:a")["briefing"] == ""


def test_an_old_entry_with_nothing_waiting_is_listed_last_and_stays(ledger, no_key):
    fleet = Fleet(*(FakeSession(n) for n in "abcd"))
    tree = make_tree(ledger, fleet)
    prime(tree)
    now = T0 + 20000
    old = now - ctxsum_tree.STACK_STALE_AFTER - 100
    ask(ledger, "b", "g1", at=old - 5)
    ask(ledger, "c", "g2", at=old - 5)
    ledger.push_stack("a", old, now=old, left_for="x")
    ledger.push_stack("b", old - 1, now=old, left_for="x",
                      waiting=[{"kind": "gate", "key": "g1", "ref": "g1", "quote": "", "ts": old}])
    ledger.push_stack("c", old - 2, now=old, left_for="x",
                      waiting=[{"kind": "gate", "key": "g2", "ref": "g2", "quote": "", "ts": old}])
    ledger.push_stack("d", now - 60, now=now, left_for="x")
    ledger.add_touch("x", "open", "1", now - 30, now=now)
    ask(ledger, "c", "g2", status="answered", answered_by="user", answered_at=now - 10)
    shown = tree.stack_view(now=now)
    assert ctxsum_tree.STACK_STALE_AFTER == 7200.0 and shown["stale_after"] == 7200.0
    # d: recent; b: old but still waited on; a: old, nothing ever waited;
    # c: old, what waited is settled now (the pass removes it as resolved)
    assert [(e["session"], e["stale"]) for e in shown["entries"]] == [
        ("d", False), ("b", False), ("a", True), ("c", True)]
    out = tree.advance_stack(tree.infos(), {}, now + 86400)
    assert out["removed"] == {"resolved": 1}
    assert stack_names(ledger) == ["d", "a", "b"]
    assert all(e["removed_by"] != "aged" for e in ledger.stack_history())
    assert [e["session"] for e in tree.stack_view(now=now + 86400)["entries"]] == ["b", "d", "a"]


def test_leaving_a_session_puts_it_on_the_stack_and_returning_takes_it_off(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c"))
    tree = make_tree(ledger, fleet)
    prime(tree)
    ledger.add_segment_summary(ledger.new_segment("a", "t", 1, "", T0), "a", fmt=1, ok=True,
                               now=T0, title="로그인 버그 수정")
    exchange(ledger, "b", 1, digest="사용자: 배포해 줘\n에이전트: 배포했다")
    ask(ledger, "a", "g1", at=T0 + 1)
    ledger.add_touch("a", "open", "1", T0 + 10, now=T0 + 10)
    out = tree.advance_stack(tree.infos(), {}, T0 + 11)
    assert out == {"pushed": 0, "removed": {}} and ledger.state("focus")["session"] == "a"
    ledger.add_touch("a", "input", "2", T0 + 20, now=T0 + 20)
    ledger.add_touch("b", "open", "3", T0 + 30, now=T0 + 30)
    assert tree.advance_stack(tree.infos(), {}, T0 + 31)["pushed"] == 1
    entry = ledger.stack()[0]
    assert (entry["session"], entry["stopped_at"], entry["left_for"]) == ("a", T0 + 20, "b")
    assert (entry["gist"], entry["gist_source"]) == ("로그인 버그 수정", "segment")
    assert [(w["kind"], w["key"]) for w in entry["waiting"]] == [("gate", "g1")]

    ledger.add_touch("c", "open", "4", T0 + 40, now=T0 + 40)
    tree.advance_stack(tree.infos(), {}, T0 + 41)
    assert stack_names(ledger) == ["b", "a"]                        # the place left last first
    b = ledger.stack()[0]
    assert b["gist_source"] == "exchange" and b["gist"].startswith("사용자: 배포해 줘")

    ledger.add_touch("a", "open", "5", T0 + 50, now=T0 + 50)
    out = tree.advance_stack(tree.infos(), {}, T0 + 51)
    assert out == {"pushed": 1, "removed": {"returned": 1}}
    assert stack_names(ledger) == ["c", "b"]
    assert ledger.stack_history("a")[0]["removed_by"] == "returned"
    shown = tree.stack_view()
    assert shown["focus"] == {"session": "a", "at": T0 + 50}
    assert [e["node"] for e in shown["entries"]] == ["s:c", "s:b"]
    assert shown["removed"][0]["session"] == "a"


def test_a_touch_that_does_not_move_the_focus_changes_nothing(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"))
    tree = make_tree(ledger, fleet)
    ledger.add_touch("a", "open", "1", T0, now=T0)
    ledger.add_touch("b", "visit", "closing", T0 + 5, now=T0, focus=False)
    tree.advance_stack(tree.infos(), {}, T0 + 6)
    assert ledger.stack() == [] and ledger.state("focus")["session"] == "a"


def test_a_touch_filed_late_does_not_move_the_focus_back(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c"))
    tree = make_tree(ledger, fleet)
    prime(tree)
    ledger.add_touch("a", "open", "1", T0 + 10, now=T0 + 10)
    ledger.add_touch("b", "open", "2", T0 + 30, now=T0 + 30)
    tree.advance_stack(tree.infos(), {}, T0 + 31)
    # Exchanges are read at their turn's end: these were typed before T0+30.
    ledger.add_touch("a", "input", "x1", T0 + 20, now=T0 + 60)
    ledger.add_touch("c", "input", "x2", T0 + 25, now=T0 + 60)
    out = tree.advance_stack(tree.infos(), {}, T0 + 61)
    assert ledger.state("focus") == {"session": "b", "at": T0 + 30}
    assert out["pushed"] == 1 and stack_names(ledger) == ["c", "a"]
    assert {e["session"]: e["stopped_at"] for e in ledger.stack()} == {"a": T0 + 20, "c": T0 + 25}
    # A late touch older than the session's last entry does not bring it back.
    ledger.add_touch("c", "open", "3", T0 + 70, now=T0 + 70)       # returns to c
    ledger.add_touch("b", "open", "4", T0 + 80, now=T0 + 80)
    tree.advance_stack(tree.infos(), {}, T0 + 81)
    ledger.remove_stack(ledger.stack_entry("a")["id"], "manual", T0 + 82)
    ledger.add_touch("a", "input", "x3", T0 + 15, now=T0 + 90)
    tree.advance_stack(tree.infos(), {}, T0 + 91)
    assert stack_names(ledger) == ["c"]


def test_an_entry_leaves_when_its_session_ends_or_what_waited_is_settled(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"), FakeSession("c"), FakeSession("d"))
    tree = make_tree(ledger, fleet)
    prime(tree)
    ask(ledger, "a", "g1")
    ask(ledger, "a", "g2")
    for i, name in enumerate("abcd"):
        ledger.add_touch(name, "open", "1", T0 + 10 * i, now=T0)
    tree.advance_stack(tree.infos(), {}, T0 + 40)
    assert stack_names(ledger) == ["c", "b", "a"]
    ask(ledger, "a", "g1", status="answered", answered_by="session")
    assert tree.advance_stack(tree.infos(), {}, T0 + 41)["removed"] == {}    # g2 still waits
    ask(ledger, "a", "g3")                                         # asked after it was left
    ask(ledger, "a", "g2", status="answered", answered_by="session")
    assert tree.advance_stack(tree.infos(), {}, T0 + 42)["removed"] == {"resolved": 1}
    fleet["b"].status_value = "exited"
    del fleet.sessions["c"]
    assert tree.advance_stack(tree.infos(), {}, T0 + 43)["removed"] == {"session_end": 2}
    assert ledger.stack() == []
    assert [e["removed_by"] for e in ledger.stack_history()] == [
        "session_end", "session_end", "resolved"]
    # An entry pushed with nothing waiting stays until the person returns.
    ledger.add_touch("a", "open", "2", T0 + 50, now=T0)
    tree.advance_stack(tree.infos(), {}, T0 + 51)
    assert stack_names(ledger) == ["d"]
    assert tree.advance_stack(tree.infos(), {}, T0 + 5000)["removed"] == {}


def test_the_stack_is_capped_and_an_ended_or_old_place_is_not_pushed(ledger, no_key):
    names = [f"s{i}" for i in range(6)]
    fleet = Fleet(*(FakeSession(n) for n in names))
    tree = make_tree(ledger, fleet)
    prime(tree)
    for i, name in enumerate(names):
        ledger.add_touch(name, "open", "1", T0 + i, now=T0)
    out = tree.advance_stack(tree.infos(), {"ctxsum_stack_max": 3}, T0 + 10)
    assert out == {"pushed": 5, "removed": {"cap": 2}}
    assert stack_names(ledger) == ["s4", "s3", "s2"]

    fleet2 = Fleet(FakeSession("old"), FakeSession("dead", status="exited"), FakeSession("now"))
    led2 = ctxsum_store.Ledger(ledger.path.parent / "second.sqlite")
    try:
        tree2 = make_tree(led2, fleet2)
        prime(tree2)
        led2.add_touch("old", "open", "1", T0 - 90000, now=T0)
        led2.add_touch("dead", "open", "1", T0 - 50, now=T0)
        led2.add_touch("now", "open", "1", T0, now=T0)
        assert tree2.advance_stack(tree2.infos(), {}, T0 + 1)["pushed"] == 0
        assert led2.stack() == []
    finally:
        led2.close()


def test_the_screens_touch_settles_the_stack_at_once(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"))
    tree = make_tree(ledger, fleet)
    tree.touch("a", "open", T0, {}, T0)
    out = tree.touch("b", "panel", None, {}, T0 + 5)
    assert out["touch"]["kind"] == "panel" and out["touch"]["at"] == T0 + 5
    # the answer is the touch alone; the stack is still kept in the ledger
    assert set(out) == {"touch"}
    assert ledger.state("focus")["session"] == "b" and stack_names(ledger) == ["a"]
    assert tree.stack_view(now=T0 + 5)["entries"][0]["waiting"] == []
    assert tree.touch("b", "panel", T0 + 5, {}, T0 + 6)["touch"]["new"] is False
    for name, kind, status in (("zz", "open", 404), ("a", "input", 400)):
        with pytest.raises(ctxsum_tree.TreeError) as err:
            tree.touch(name, kind, None, {}, T0)
        assert err.value.status == status
    assert tree.stack_remove("a", T0 + 9)["entries"] == []
    assert ledger.stack_history("a")[0]["removed_by"] == "manual"
    with pytest.raises(ctxsum_tree.TreeError):
        tree.stack_remove("a", T0 + 9)


def test_the_stack_view_marks_which_waiting_questions_are_still_open(ledger, no_key):
    fleet = Fleet(FakeSession("a"), FakeSession("b"))
    tree = make_tree(ledger, fleet)
    summarize(ledger, "a", "로그인을 고친다", state="검토 대기")
    ask(ledger, "a", "g1")
    ask(ledger, "a", "g2")
    tree.touch("a", "open", T0, {}, T0)
    tree.touch("b", "open", T0 + 1, {}, T0 + 1)
    ask(ledger, "a", "g1", status="answered", answered_by="session")
    entry = tree.stack_view()["entries"][0]
    assert [(w["key"], w["open"]) for w in entry["waiting"]] == [("g1", False), ("g2", True)]
    assert (entry["goal"], entry["state"]) == ("로그인을 고친다", "검토 대기")


# --------------------------------------------------------------------------- #
# group summaries
# --------------------------------------------------------------------------- #
def family(ledger):
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    run(tree.tick({}, bundles=False))
    summarize(ledger, "s7341", "맥락 요약 기능을 이끈다")
    summarize(ledger, "s7341-a", "1단계: 구간과 요약")
    summarize(ledger, "s7341-b", "2단계: 사건 인용")
    return fleet, tree


def test_a_group_summary_is_written_from_its_childrens_summaries(ledger, no_key, llm_fake):
    _, tree = family(ledger)
    out = run(tree.refresh_bundles({}, T0 + 10))
    assert out == {"due": 1, "written": 1, "calls": 1, "errors": []}
    call = llm_fake["prompts"][0]
    assert (call["purpose"], call["feature"]) == ("bundle", "ctxsum")
    assert "1단계: 구간과 요약" in call["prompt"] and "맥락 요약 기능을 이끈다" in call["prompt"]
    assert "s7341-c" not in call["prompt"]                         # it has no summary yet
    node = find(view(tree, prune_branches=False)["roots"], "g:session:s7341")
    assert node["summary"]["title"] == "맥락 요약" and node["summary"]["stale"] is False
    assert node["summary"]["differences"] == ["s7341-a: 1단계", "s7341-b: 2단계"]
    row = ledger.bundle_summaries("unified")["g:session:s7341"]
    assert row["body"].startswith("세 세션이") and "차이:" in row["body"]
    assert (row["provider"], row["model"]) == ("local", "sum-model")
    assert ["s:s7341-a", 1] in row["members"]
    assert run(tree.refresh_bundles({}, T0 + 5000))["due"] == 0     # nothing changed


def test_a_changed_child_summary_makes_it_stale_and_the_interval_spaces_the_calls(
        ledger, no_key, llm_fake):
    _, tree = family(ledger)
    first = time.time()
    run(tree.refresh_bundles({}, first))
    summarize(ledger, "s7341-a", "1단계: 구간과 요약(완료)")
    node = find(view(tree, prune_branches=False)["roots"], "g:session:s7341")
    assert node["summary"]["stale"] is True and node["summary"]["title"] == "맥락 요약"
    assert run(tree.refresh_bundles({}, first + 60))["due"] == 0   # within the interval
    out = run(tree.refresh_bundles({}, first + 700))
    assert (out["due"], out["written"]) == (1, 1) and len(llm_fake["prompts"]) == 2
    assert run(tree.refresh_bundles(
        {"ctxsum_tree_bundle_min_interval": 0}, first + 701))["due"] == 0


def test_a_failed_group_summary_is_kept_as_an_attempt_and_spaced_too(ledger, no_key, llm_fake):
    _, tree = family(ledger)
    llm_fake["text"] = "죄송합니다"
    start = time.time()
    out = run(tree.refresh_bundles({}, start))
    assert out == {"due": 1, "written": 0, "calls": 1, "errors": ["unparsable"]}
    assert ledger.bundle_summaries("unified") == {}
    assert run(tree.refresh_bundles({}, start + 60))["due"] == 0
    llm_fake["text"], llm_fake["error"] = BUNDLE_JSON, "backend down"
    assert run(tree.refresh_bundles({}, start + 700))["errors"] == ["backend down"]
    llm_fake["error"] = None
    llm_fake["configured"] = False
    out = run(tree.refresh_bundles({}, start + 1400))
    assert out["errors"] == ["llm_not_configured"] and out["calls"] == 0


def test_a_pass_writes_the_deepest_groups_first_and_stops_at_its_budget(
        ledger, no_key, llm_fake):
    _, tree = family(ledger)
    summarize(ledger, "s7341-b-rev", "2단계 검토")
    out = run(tree.refresh_bundles({}, T0, limit=1))
    assert (out["due"], out["written"]) == (2, 1)
    assert list(ledger.bundle_summaries("unified")) == ["g:session:s7341-b"]
    run(tree.refresh_bundles({}, T0 + 1))
    # The outer group's prompt carries the inner group's summary.
    assert '"group"' in llm_fake["prompts"][1]["prompt"]
    assert "세 세션이 맥락 요약 기능을 만든다." in llm_fake["prompts"][1]["prompt"]


def test_another_views_group_summary_is_written_on_request_only(ledger, no_key, llm_fake):
    _, tree = family(ledger)
    run(tree.tick({}, bundles=True))
    assert list(ledger.bundle_summaries("unified")) == ["g:session:s7341"]
    assert ledger.bundle_summaries("spawn") == {} and ledger.bundle_summaries("issue") == {}
    # The setting gates a requested summary too (claunch-5cijd.7).
    with pytest.raises(ctxsum_tree.TreeError) as caught:
        run(tree.bundle("spawn", "g:session:s7341"))
    assert (str(caught.value), caught.value.status) == ("summaries_off", 409)
    assert len(llm_fake["prompts"]) == 1
    store.set_daemon_field("ctxsum", True)
    out = run(tree.bundle("spawn", "g:session:s7341"))
    assert out["written"] is True and out["summary"]["stale"] is False
    calls = len(llm_fake["prompts"])
    assert run(tree.bundle("spawn", "g:session:s7341"))["written"] is False
    assert len(llm_fake["prompts"]) == calls
    assert run(tree.bundle("spawn", "g:session:s7341", force=True))["written"] is True
    for view_name, node, status in (("spawn", "g:session:s7341-b", 409),   # one summary only
                                    ("spawn", "s:s7341", 404), ("issue", "g:nothing", 404),
                                    ("sideways", "g:session:s7341", 400)):
        with pytest.raises(ctxsum_tree.TreeError) as err:
            run(tree.bundle(view_name, node))
        assert err.value.status == status, (view_name, node)
    llm_fake["error"] = "backend down"
    with pytest.raises(ctxsum_tree.TreeError) as err:
        run(tree.bundle("spawn", "g:session:s7341", force=True))
    assert err.value.status == 502
    with pytest.raises(ctxsum_tree.TreeError) as err:      # groups without a summary: one member
        run(tree.bundle("issue", "g:issue:claunch-5cijd"))
    assert err.value.status == 409


# --------------------------------------------------------------------------- #
# the pass, the clock
# --------------------------------------------------------------------------- #
def test_one_pass_places_files_touches_and_settles_the_stack(ledger, jev_fake, llm_fake):
    fleet = real_fleet()

    async def issues(cwd):
        return [{"id": "claunch-5cijd", "title": "대화 맥락 요약"},
                {"id": "claunch-5cijd.3", "title": "3단계 백엔드"}]
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, issues)
    fleet["s7341-a"].last_visited_at, fleet["s7341-a"].watching = iso(T0), 1
    exchange(ledger, "s7341-c", 1, at=T0 + 30)
    out = run(tree.tick({}))
    assert out["sessions"] == 6 and out["placed"] == 4 and out["touches"] == 2
    assert out["topics"] == {"judged": 2, "calls": 1, "joined": 0, "new": 2, "errors": 0}
    assert out["stack"]["pushed"] == 1 and stack_names(ledger) == ["s7341-a"]
    assert out["bundles"]["due"] == 0
    shown = view(tree, flatten_groups=False, prune_branches=False, now=T0 + 60)
    assert find(shown["roots"], "s:s7341-c")["issue_title"] == "3단계 백엔드"
    # the focus and the stack are kept, and no view carries them (claunch-5cijd.10)
    assert "focus" not in find(shown["roots"], "s:s7341-c")
    assert "focus" not in shown and "stack" not in shown
    assert ledger.state("focus")["session"] == "s7341-c"
    # s7341 was placed by the topic rule: its family stands inside that group.
    topic = ledger.tree_node("s7341")["parent"]
    assert shape(shown["roots"])[topic].keys() == {"g:session:s7341"}
    assert shape(view(tree, prune_branches=False, now=T0 + 60)["roots"]).keys() >= {
        "g:session:s7341"}


def test_the_clock_runs_the_tree_pass_without_the_model_while_the_feature_is_off(
        home, ledger, no_key):
    # The pass runs in both states (claunch-5cijd.7); the setting only decides
    # whether it may call the model. Each check waits for the pass to finish:
    # asserting right after the tick races the placement thread
    # (claunch-6t2m1.1.1.1).
    fleet = real_fleet()
    tree = make_tree(ledger, fleet)
    passes = []
    tick = tree.tick

    async def recorded(cfg=None, **kw):
        passes.append(kw.get("llm"))
        return await tick(cfg, **kw)
    tree.tick = recorded
    clock = ctxsum.ContextSummaryClock(fleet, ctxsum.Summarizer(ledger), tree=tree, tree_poll=0)

    async def settle():
        deadline = time.monotonic() + 30
        while ctxsum.TREE_JOB in clock._running:
            assert time.monotonic() < deadline, "the tree pass did not finish"
            await asyncio.sleep(0.01)

    async def scenario():
        await clock.tick()                                         # off by default
        await settle()
        assert passes == [False]
        assert len(ledger.tree_nodes()) == 4                       # the rules place without the model
        store.set_daemon_field("ctxsum", True)
        await clock.tick()
        await settle()
        assert passes == [False, True]
        assert len(ledger.tree_nodes()) == 4
        await clock.shutdown()
    run(scenario())


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def test_the_routes(home, monkeypatch, no_key, llm_fake, jev_fake):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    fleet = real_fleet()

    async def scenario():
        app = web.Application()
        app["manager"] = fleet
        ctxsum.install(app)
        tree = app["ctxsum_tree"]
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = await (await client.get("/api/ctxsum")).json()
            assert body["settings"]["tree"]["stack_max"] == 12
            resp = await client.put("/api/ctxsum", json={"stack_max": 5, "tree_prune_after": 0})
            assert (await resp.json())["settings"]["tree"]["stack_max"] == 5
            assert (await client.put("/api/ctxsum", json={"tree_topic_ratio": 0.5})).status == 400

            # Before any pass: nothing is placed, every session is a root.
            body = await (await client.get("/api/ctxsum/tree")).json()
            assert body["view"] == "unified" and body["counts"]["pending"] == 6
            assert body["settings"]["enabled"] is False and body["settings"]["prune_after"] == 0.0

            body = await (await client.post("/api/ctxsum/tree/refresh",
                                            json={"bundles": False})).json()
            assert body["result"]["placed"] == 4 and "bundles" not in body["result"]
            body = await (await client.get("/api/ctxsum/tree?flatten=0")).json()
            assert ids(body["roots"]) == ["g:session:s7341", "s:s29"]
            assert (await client.get("/api/ctxsum/tree?view=sideways")).status == 400
            body = await (await client.get("/api/ctxsum/tree?view=issue&prune=0")).json()
            assert "g:noissue" in ids(body["roots"])
            fleet["s29"].status_value = "exited"
            body = await (await client.get("/api/ctxsum/tree")).json()
            assert ids(body["roots"]) == ["g:session:s7341"]
            assert body["counts"]["quiet_roots"] == 1 == body["counts"]["quiet_sessions"]
            body = await (await client.get("/api/ctxsum/tree?quiet=1")).json()
            assert ids(body["roots"]) == ["g:session:s7341", "s:s29"]
            assert body["settings"]["quiet"] is True
            fleet["s29"].status_value = "idle"

            resp = await client.post("/api/ctxsum/touch", json={"session": "s7341-a"})
            assert resp.status == 200
            body = await (await client.post(
                "/api/ctxsum/touch", json={"session": "s7341-c", "kind": "panel"})).json()
            assert set(body) == {"touch"} and body["touch"]["kind"] == "panel"
            for bad in ({"session": "zz"}, {"session": "s29", "kind": "x"}, {"kind": "open"},
                        {"session": "s29", "at": "now"}):
                resp = await client.post("/api/ctxsum/touch", json=bad)
                assert resp.status in (400, 404), bad
            # the stack is kept in the ledger and not routed (claunch-5cijd.10)
            assert stack_names(tree.ledger) == ["s7341-a"]
            assert (await client.get("/api/ctxsum/stack")).status in (404, 405)
            assert (await client.post(
                "/api/ctxsum/stack/remove", json={"session": "s7341-a"})).status in (404, 405)

            body = await (await client.post("/api/ctxsum/tree/move", json={
                "node": "s:s29", "new_group": "머지"})).json()
            assert body == {"node": "s:s29", "parent": "g:user:1"}
            resp = await client.post("/api/ctxsum/tree/move",
                                     json={"node": "s:s7341", "parent": "s:s7341-a"})
            assert resp.status == 400 and "own branch" in (await resp.json())["error"]
            for bad in ({}, {"node": "s:s29", "parent": 3}, ["x"]):
                assert (await client.post("/api/ctxsum/tree/move", json=bad)).status == 400

            resp = await client.post("/api/ctxsum/tree/bundles",
                                     json={"node": "g:session:s7341"})
            assert resp.status == 409                              # no child summaries yet
            led = tree.ledger
            summarize(led, "s7341-a", "1단계")
            summarize(led, "s7341-c", "3단계")
            resp = await client.post("/api/ctxsum/tree/bundles",
                                     json={"node": "g:session:s7341"})
            assert (resp.status, (await resp.json())["error"]) == (409, "summaries_off")
            body = await (await client.post("/api/ctxsum/tree/refresh")).json()
            assert body["result"]["topics"] is None and "bundles" not in body["result"]
            # off, nothing in the body turns the calls on (REVIEW NOTE 23:35)
            led.new_group("topic", "맥락 요약", created_by="jev", now=T0)
            body = await (await client.post("/api/ctxsum/tree/refresh",
                                            json={"llm": True, "bundles": True})).json()
            assert body["result"]["topics"] is None and "bundles" not in body["result"]
            assert jev_fake["calls"] == [] and llm_fake["prompts"] == []
            await asyncio.to_thread(store.set_daemon_field, "ctxsum", True)
            body = await (await client.post(
                "/api/ctxsum/tree/bundles", json={"node": "g:session:s7341"})).json()
            assert body["written"] is True and body["summary"]["title"] == "맥락 요약"
            body = await (await client.post("/api/ctxsum/tree/refresh")).json()
            assert body["result"]["bundles"]["due"] == 0
        finally:
            await client.close()
            app["ctxsum"].ledger.close()
    run(scenario())


# --------------------------------------------------------------------------- #
# the budget (claunch-5cijd.4)
# --------------------------------------------------------------------------- #
def test_a_topic_judgment_waits_for_the_budget_and_leaves_no_retry_mark(ledger, jev_fake):
    fleet = Fleet(FakeSession("m1", task="맥락 요약 문서를 고친다"))
    tree = make_tree(ledger, fleet)
    ledger.new_group("topic", "맥락 요약", created_by="jev", now=T0)
    jev_fake["mine"] = {"맥락 요약": 0.97}
    ledger.add_spend("jev_segment", 80, now=T0)
    out = run(tree.place_topics(tree.infos(), {"ctxsum_budget_tokens": 100}, T0))
    assert out == {"judged": 0, "calls": 0, "joined": 0, "new": 0, "errors": 0,
                   "budget": "exceeded"}
    assert jev_fake["calls"] == [] and ledger.tree_node("m1") is None
    assert ledger.state("topic_try:m1") is None
    # Room again (the same pass time: no TOPIC_RETRY wait applies).
    out = run(tree.place_topics(tree.infos(), {"ctxsum_budget_tokens": 10_000}, T0))
    assert (out["joined"], out["calls"]) == (1, 1) and "budget" not in out
    used = ledger.spend_since(0)["by_kind"]["jev_topic"]
    assert (used["calls"], used["estimated_calls"]) == (1, 1)     # the fake reports no usage
    assert used["tokens"] > 0


def test_a_session_with_no_candidate_group_is_placed_whatever_the_budget(ledger, jev_fake):
    tree = make_tree(ledger, Fleet(FakeSession("first", task="무언가를 한다")))
    ledger.add_spend("jev_segment", 100, now=T0)
    out = run(tree.place_topics(tree.infos(), {"ctxsum_budget_tokens": 100}, T0))
    assert (out["calls"], out["new"]) == (0, 1) and "budget" not in out


def test_a_group_summary_call_carries_the_ctxsum_time_limit(ledger, no_key, llm_fake):
    _, tree = family(ledger)
    now = time.time()
    out = run(tree.refresh_bundles({"ctxsum_llm_timeout": 240}, now))
    assert (out["written"], out["calls"]) == (1, 1)
    assert [(c["purpose"], c["timeout"]) for c in llm_fake["prompts"]] == [("bundle", 240.0)]


def test_a_group_summary_waits_for_the_budget_and_files_no_attempt(ledger, no_key, llm_fake):
    _, tree = family(ledger)
    now = time.time()
    ledger.add_spend("segment", 100, now=now)
    out = run(tree.refresh_bundles({"ctxsum_budget_tokens": 100}, now))
    assert out == {"due": 1, "written": 0, "calls": 0, "errors": ["budget_exceeded"]}
    assert llm_fake["prompts"] == [] and ledger.bundle_attempts("unified") == {}
    with pytest.raises(ctxsum_tree.TreeError) as caught:
        store.set_daemon_field("ctxsum", True)
        store.set_daemon_field("ctxsum_budget_tokens", 100)
        run(tree.bundle("unified", "g:session:s7341"))
    assert (str(caught.value), caught.value.status) == ("budget_exceeded", 429)
    # No attempt was filed, so the interval does not hold the next pass back.
    out = run(tree.refresh_bundles({"ctxsum_budget_tokens": 100_000}, now + 1))
    assert (out["written"], out["calls"]) == (1, 1)
    used = ledger.spend_since(0)["by_kind"]["bundle"]
    assert used["calls"] == 1
    assert used["tokens"] == len(llm_fake["prompts"][0]["prompt"]) // 3 + 7


# --------------------------------------------------------------------------- #
# titles are read incrementally (claunch-c2k7k.1)
# --------------------------------------------------------------------------- #
class Boards:
    """A stand-in for the daemon's board reader: rows by cwd, and every read.

    A cwd in ``boardless`` answers ``None`` -- the reader's "no board here",
    which is not an empty board (claunch-c2k7k.1.1)."""

    def __init__(self, rows, boardless=()):
        self.rows = rows
        self.boardless = set(boardless)
        self.calls = []

    async def __call__(self, cwd):
        self.calls.append(cwd)
        if cwd in self.boardless:
            return None
        return self.rows.get(cwd, [])


def titled_fleet(*sessions):
    return Fleet(*sessions)


def test_a_tick_that_changes_nothing_reads_no_board(ledger):
    boards = Boards({"/repo": [{"id": "x.1", "title": "하나"}]})
    fleet = titled_fleet(FakeSession("a", issue="x.1", cwd="/repo"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    assert boards.calls == ["/repo"] and tree._titles == {"x.1": "하나"}
    run(tree.refresh_titles(tree.infos(), T0 + 10))
    assert boards.calls == ["/repo"], "a tick with nothing new must not read"


def test_a_session_in_a_new_directory_reads_only_that_directory(ledger):
    boards = Boards({"/repo": [{"id": "x.1", "title": "하나"}],
                     "/other": [{"id": "y.1", "title": "다른 보드"}]})
    fleet = titled_fleet(FakeSession("a", issue="x.1", cwd="/repo"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    fleet.sessions["b"] = FakeSession("b", issue="y.1", cwd="/other")   # add
    run(tree.refresh_titles(tree.infos(), T0 + 10))
    assert boards.calls == ["/repo", "/other"]
    assert tree._titles == {"x.1": "하나", "y.1": "다른 보드"}


def test_a_removed_session_drops_its_title_and_its_return_reads_again(ledger):
    boards = Boards({"/repo": [{"id": "x.1", "title": "하나"}],
                     "/other": [{"id": "y.1", "title": "다른 보드"}]})
    fleet = titled_fleet(FakeSession("a", issue="x.1", cwd="/repo"),
                         FakeSession("b", issue="y.1", cwd="/other"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    del fleet.sessions["b"]                                             # remove
    run(tree.refresh_titles(tree.infos(), T0 + 10))
    assert tree._titles == {"x.1": "하나"}
    fleet.sessions["b"] = FakeSession("b", issue="y.1", cwd="/other")
    run(tree.refresh_titles(tree.infos(), T0 + 20))                     # returned
    assert boards.calls[-1] == "/other" and tree._titles["y.1"] == "다른 보드"


def test_a_changed_title_is_read_again_after_the_ttl(ledger):
    boards = Boards({"/repo": [{"id": "x.1", "title": "하나"}]})
    fleet = titled_fleet(FakeSession("a", issue="x.1", cwd="/repo"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    boards.rows["/repo"][0]["title"] = "고친 제목"                        # rename
    run(tree.refresh_titles(tree.infos(), T0 + 10))
    assert tree._titles == {"x.1": "하나"}, "inside the TTL the map is kept"
    run(tree.refresh_titles(tree.infos(), T0 + ctxsum_tree.TITLES_TTL))
    assert tree._titles == {"x.1": "고친 제목"}


def test_incremental_titles_give_the_same_tree_as_a_full_read(ledger):
    """The pass the clock runs must land on the same dict a from-scratch read
    does -- otherwise the saving is a stale label. Three invalidations are
    walked: a session added (in another directory), one removed, a title
    renamed."""
    boards = Boards({"/repo": [{"id": "x.1", "title": "하나"},
                              {"id": "x.2", "title": "둘"}],
                     "/other": [{"id": "y.1", "title": "다른 보드"}]},
                    boardless={"/gone"})
    fleet = titled_fleet(FakeSession("a", issue="x.1", cwd="/repo"),
                         FakeSession("b", issue="x.2", cwd="/repo"),
                         FakeSession("d", issue="d.9", cwd="/gone"))
    inc = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(inc.tick({}, bundles=False, llm=False))
    fleet.sessions["c"] = FakeSession("c", issue="y.1", cwd="/other")   # add
    run(inc.tick({}, bundles=False, llm=False))
    del fleet.sessions["a"]                                             # remove
    run(inc.tick({}, bundles=False, llm=False))
    boards.rows["/repo"][1]["title"] = "고친 둘"                          # rename
    run(inc.tick({}, bundles=False, llm=False))
    at = T0 + 10
    # One board per pass: the directories rotate over the next passes, and
    # after them the incremental map must equal a from-scratch read's.
    for _ in range(4):
        run(inc.refresh_titles(inc.infos(), at + ctxsum_tree.TITLES_TTL))

    fresh = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    for _ in range(4):
        run(fresh.refresh_titles(fresh.infos(), at + ctxsum_tree.TITLES_TTL))
    assert inc._titles == fresh._titles
    assert inc.view("issue", {}, now=at) == fresh.view("issue", {}, now=at)


def test_an_unresolved_board_does_not_starve_the_others(ledger):
    """A board that never lists the id is due on every pass; with a sorted
    ``due[0]`` only, the board that sorts first would be read forever and the
    other never (claunch-c2k7k.1 review). A boardless cwd in the same set
    must not take the pass's one slot either (claunch-c2k7k.1.1)."""
    boards = Boards({"/zzz/repo": [{"id": "a.1", "title": "건강한 보드"}]},
                    boardless={"/aaa/gone"})
    fleet = titled_fleet(FakeSession("a", issue="z.9", cwd="/aaa/broken"),
                         FakeSession("g", issue="g.9", cwd="/aaa/gone"),
                         FakeSession("b", issue="a.1", cwd="/zzz/repo"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    for step in range(6):
        run(tree.refresh_titles(tree.infos(), T0 + step * 20))
    assert "/zzz/repo" in boards.calls, boards.calls
    assert tree._titles["a.1"] == "건강한 보드"
    assert boards.calls.count("/aaa/gone") == 1, (
        "a boardless cwd is not due between TTLs: " + repr(boards.calls))


def test_an_unresolved_board_is_retried_on_the_retry_window_not_every_pass(ledger):
    boards = Boards({})
    fleet = titled_fleet(FakeSession("a", issue="z.9", cwd="/aaa/broken"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    run(tree.refresh_titles(tree.infos(), T0 + 10))
    assert boards.calls == ["/aaa/broken"]
    run(tree.refresh_titles(tree.infos(), T0 + ctxsum_tree.TITLES_RETRY))
    assert boards.calls == ["/aaa/broken", "/aaa/broken"]


def test_a_boardless_cwd_is_resolved_on_the_ttl_not_the_retry_window(ledger):
    """``None`` is "no board", so there is nothing to retry every 30 s: the
    cwd is looked at again when its TTL comes round (claunch-c2k7k.1.1)."""
    boards = Boards({}, boardless={"/aaa/gone"})
    fleet = titled_fleet(FakeSession("g", issue="g.9", cwd="/aaa/gone"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    run(tree.refresh_titles(tree.infos(), T0 + ctxsum_tree.TITLES_RETRY))
    assert boards.calls == ["/aaa/gone"], "no re-resolve inside the TTL"
    run(tree.refresh_titles(tree.infos(), T0 + ctxsum_tree.TITLES_TTL))
    assert boards.calls == ["/aaa/gone", "/aaa/gone"]


def test_a_boardless_cwd_reads_again_when_its_board_appears(ledger):
    """A directory that files on no board may gain one; the TTL window is
    when that is noticed, and the title then comes in without a restart."""
    boards = Boards({"/aaa/gone": [{"id": "g.9", "title": "생긴 보드"}]},
                    boardless={"/aaa/gone"})
    fleet = titled_fleet(FakeSession("g", issue="g.9", cwd="/aaa/gone"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    assert tree._titles == {} and "/aaa/gone" in tree._boardless
    boards.boardless.clear()                            # bd init ran
    run(tree.refresh_titles(tree.infos(), T0 + 10))
    assert tree._titles == {}, "inside the TTL nothing is re-resolved"
    run(tree.refresh_titles(tree.infos(), T0 + ctxsum_tree.TITLES_TTL))
    assert tree._titles == {"g.9": "생긴 보드"}
    assert tree._boardless == set()


def test_the_issues_callback_says_no_board_rather_than_an_empty_one(home, monkeypatch):
    """The daemon's reader must answer ``None`` where no board exists, so the
    rotation can drop the cwd (claunch-c2k7k.1.1). A path that is gone is a
    boardless directory, not an error: the real resolver runs here."""
    from claude_launcher.daemon import beads as daemon_beads

    class Board:
        def __init__(self):
            self.roots = []

        async def issues_or_stale(self, root):
            self.roots.append(root)
            return [{"id": "x.1"}]

    async def scenario():
        app = web.Application()
        app["manager"] = object()
        board = Board()
        app["beads"] = board
        tree = ctxsum_tree.install(app, SimpleNamespace(ledger=None))
        # a worktree whose directory is gone: no board, and no exception
        assert await tree._issues("/nonexistent/s7458-worktree/deleted") is None
        assert board.roots == []
        monkeypatch.setattr(daemon_beads, "_board_root", lambda cwd: "/repo")
        assert await tree._issues("/somewhere") == [{"id": "x.1"}]
        assert board.roots == ["/repo"]
        # no board service wired in is boardless too, not an empty board
        bare = web.Application()
        bare["manager"] = object()
        reader = ctxsum_tree.install(bare, SimpleNamespace(ledger=None))
        assert await reader._issues("/repo") is None

    run(scenario())


def test_a_boardless_cwd_leaving_and_returning_is_looked_at_again(ledger):
    """A cwd that leaves ``wanted`` and comes back may be a different
    directory or session, so it is resolved at once, not at the old TTL."""
    boards = Boards({"/aaa/gone": [{"id": "g.9", "title": "생긴 보드"}]},
                    boardless={"/aaa/gone"})
    fleet = titled_fleet(FakeSession("g", issue="g.9", cwd="/aaa/gone"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))
    del fleet.sessions["g"]                             # the session exits
    run(tree.refresh_titles(tree.infos(), T0 + 10))
    assert tree._boardless == set()
    boards.boardless.clear()
    fleet.sessions["g"] = FakeSession("g", issue="g.9", cwd="/aaa/gone")
    run(tree.refresh_titles(tree.infos(), T0 + 20))     # well inside the TTL
    assert tree._titles == {"g.9": "생긴 보드"}


def test_a_new_session_is_read_even_while_an_unresolved_board_waits(ledger):
    """The retry window must not empty the due set for a directory that has
    never been read (claunch-c2k7k.1 review point 4). A boardless cwd joining
    the same pass is read once and then leaves the rotation alone
    (claunch-c2k7k.1.1)."""
    boards = Boards({"/mmm/new": [{"id": "n.1", "title": "새 보드"}]},
                    boardless={"/bbb/gone"})
    fleet = titled_fleet(FakeSession("a", issue="z.9", cwd="/aaa/broken"))
    tree = ctxsum_tree.Tree(lambda: ledger, fleet.list, boards)
    run(tree.refresh_titles(tree.infos(), T0))          # /aaa/broken, stays due
    fleet.sessions["g"] = FakeSession("g", issue="g.9", cwd="/bbb/gone")
    fleet.sessions["n"] = FakeSession("n", issue="n.1", cwd="/mmm/new")
    run(tree.refresh_titles(tree.infos(), T0 + 5))      # the boardless one first
    assert boards.calls[-1] == "/bbb/gone"
    run(tree.refresh_titles(tree.infos(), T0 + 10))     # the new board next
    assert "/mmm/new" in boards.calls
    assert tree._titles["n.1"] == "새 보드"
