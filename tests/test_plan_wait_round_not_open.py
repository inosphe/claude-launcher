"""A round whose plan is not open yet is 3, not 2 (claunch-cmiw7).

``claunch gate plan-waiting`` used to fold "this round's plan has not been
opened yet" into ``CANNOT_TELL`` (2). Three of those end the wait
``undecidable``, and ``improv-worker-v2`` sent that to ``plan-wait-unclear``
-- an ask with no deadline. So a round whose plan the trigger had not yet
opened stopped for a person who owed nothing: s6559 sat there 211,487 seconds
(about 2.4 days) with no decision anywhere on the user.

The distinction the gate now draws, and what is pinned here:

* **3 -- the round opens it.** A plan row that names another run or round, or
  no row at all while the probe names a run. A plan that does not exist holds
  no decision, and the round's own session opens it (``plan_new_round``).
* **2 -- still unknown.** No plan database, a probe with no run to compare,
  an unreadable row. ``docs/plan-coding-approval.md`` 규칙 1 keeps these on
  the stop side; folding them into 0 would walk a round past a plan it could
  not read.

A plan written before rounds (no ``run``) and a probe that names no run are
read as before: the gate answers about the plan it found.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import plan_waiting as gate  # noqa: E402  (the tools/ entry, as a gate runs it)

from claude_launcher.daemon import paths  # noqa: E402
from claude_launcher.plan import store as plan_store  # noqa: E402


def _round_plan(run, rnd, session="s1", steps=None):
    """A real plan in a real round, written through the store."""
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    store.new_round(session, session, run=run, round=rnd)
    plan = store.get(session)
    store.set(session, session, plan["revision"], title="round",
              steps=steps or [{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}])


def _decision(node_id="c1"):
    return {"id": node_id, "kind": "decision", "title": "어느 쪽으로 갈까",
            "options": [{"label": "가", "effect": "a", "risk": "r"},
                        {"label": "나", "effect": "b", "risk": "r"}]}


# --------------------------------------------------------------------------- #
# 3: this round's plan is not open yet -- the round opens it
# --------------------------------------------------------------------------- #
def test_a_plan_of_the_previous_round_answers_round_not_open():
    """The round trigger has not opened this one yet: the previous round's
    plan says nothing about it, and it holds no decision for this round."""
    _round_plan("r1", 2, steps=[_decision()])
    summary, why, not_open = gate.read_plan(gate.db_path(), "s1", run="r1", round=3)
    assert summary is None and not_open is True
    assert "not open yet" in why


def test_a_session_with_no_plan_row_answers_round_not_open_when_the_probe_names_a_run():
    """No row at all while the probe names the run: the round's plan was never
    opened (or was cleared). Openable, so 3 -- the round opens it."""
    _round_plan("r1", 1)
    summary, why, not_open = gate.read_plan(gate.db_path(), "other", run="r1", round=1)
    assert summary is None and not_open is True
    assert "no plan" in why


def test_main_exits_three_for_a_round_that_is_not_open(monkeypatch, capsys):
    _round_plan("r1", 1)
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "2")
    assert gate.main(["--session", "s1"]) == gate.ROUND_NOT_OPEN == 3
    # The line says what to do, not that the gate failed.
    out = capsys.readouterr()
    assert "not open yet" in out.out and "plan_new_round" in out.out
    assert out.err == ""


def test_the_round_axis_is_the_same_under_both_scopes(monkeypatch, capsys):
    """`--scope` decides what a *readable* plan waits on. A round that is not
    open has no plan for either scope to read, so both answer 3."""
    _round_plan("r1", 1, steps=[_decision()])
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "2")
    for scope in gate.SCOPES:
        assert gate.main(["--session", "s1", "--scope", scope]) == gate.ROUND_NOT_OPEN
    capsys.readouterr()


def test_the_rounds_own_plan_is_judged_by_its_scope_not_answered_three(monkeypatch, capsys):
    """Guards the boundary: once the round is open, its decisions are the
    plain 1 that keeps waiting. A change that answered 3 here would walk every
    gated round past the plan panel."""
    _round_plan("r1", 2, steps=[_decision()])
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "2")
    assert gate.main(["--session", "s1", "--scope", "start"]) == gate.WAITING
    capsys.readouterr()


def test_a_previous_rounds_open_decision_does_not_hold_the_next_rounds_start(monkeypatch, capsys):
    """claunch-az237.14: a design or investigation round waits on
    ``--scope start`` before wrapup. An unchosen decision the session left in
    round 2 is sealed with that round; it is not carried into round 3 (only
    closure items are), so round 3's stop is clear."""
    _round_plan("r1", 2, steps=[_decision()])
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    store.new_round("s1", "s1", run="r1", round=3)
    plan = store.get("s1")
    assert not [n for n in plan["steps"] if n.get("kind") == "decision"]
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "3")
    assert gate.main(["--session", "s1", "--scope", "start"]) == gate.CLEAR
    assert "plan clear" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# 2: genuinely unknown -- 규칙 1 keeps these on the stop side
# --------------------------------------------------------------------------- #
def test_no_plan_database_is_still_cannot_tell(monkeypatch, capsys):
    """A probe with no store has not shown that a round is due: it cannot
    name a round to open, so it stays 2."""
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "2")
    assert gate.db_path() is None
    assert gate.main(["--session", "s1"]) == gate.CANNOT_TELL


def test_a_probe_that_names_no_run_is_cannot_tell_with_no_row(capsys):
    """Without a run the probe cannot say which round is due -- nothing to
    open, so the miss stays a cannot-tell."""
    assert gate.db_path() is None
    assert gate.main(["--session", "s1"]) == gate.CANNOT_TELL


def test_an_unreadable_row_is_still_cannot_tell():
    _round_plan("r1", 2)
    db = sqlite3.connect(gate.db_path())
    try:
        db.execute(
            "INSERT INTO plans (session, revision, doc, summary, created_at, updated_at) "
            "VALUES ('s9', 1, '{}', '[]', 'now', 'now')")
        db.commit()
    finally:
        db.close()
    summary, why, not_open = gate.read_plan(gate.db_path(), "s9", run="r1", round=2)
    assert summary is None and not_open is False
    assert "no waiting count" in why


def test_a_damaged_summary_of_the_right_round_is_not_answered_three():
    """The row is this round's; only its summary is unusable. Opening the
    round again would overwrite it -- the honest answer is 'cannot tell'.
    (The store's CHECK allows any valid JSON, so a summary with no waiting
    count is the shape a damaged row can really take.)"""
    _round_plan("r1", 2)
    db = sqlite3.connect(gate.db_path())
    try:
        db.execute("DROP TRIGGER IF EXISTS plans_revision_advances")
        db.execute("UPDATE plans SET summary = '[]' WHERE session = 's1'")
        db.commit()
    finally:
        db.close()
    summary, why, not_open = gate.read_plan(gate.db_path(), "s1", run="r1", round=2)
    assert summary is None and not_open is False
    assert "no waiting count" in why


# --------------------------------------------------------------------------- #
# read as before: a plan without a run, a probe without one
# --------------------------------------------------------------------------- #
def test_a_plan_without_a_run_is_still_read(monkeypatch, capsys):
    """Written before rounds existed, or outside a run: the gate answers
    about the plan it found, exactly as before (claunch-r3j1o.1)."""
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    store.set("s1", "s1", 0, title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}])
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "2")
    assert gate.main(["--session", "s1"]) == gate.CLEAR
    capsys.readouterr()


def test_read_summary_still_answers_the_two_tuple():
    """`read_summary` is the pair other readers use; the third answer is the
    new `read_plan`'s, and the pair must not change shape under them."""
    _round_plan("r1", 1)
    summary, why = gate.read_summary(gate.db_path(), "s1", run="r1", round=2)
    assert summary is None and "not open yet" in why


# --------------------------------------------------------------------------- #
# the notice: a round that is not open is not a stop to tell anyone about
# --------------------------------------------------------------------------- #
class _Client:
    def __init__(self, fail=False):
        self.posts = []
        self.fail = fail

    def post(self, path, body):
        self.posts.append((path, body))
        if self.fail:
            raise OSError("daemon down")
        return {"thread": {"id": "th-1"}}


def _summary(*ids):
    return {"waiting": len(ids), "waiting_decisions": len(ids),
            "blockers": [{"id": i, "kind": "decision", "title": f"t{i}", "who": "user",
                          "why": "decision not taken"} for i in ids]}


def test_a_round_that_is_not_open_forgets_an_earlier_stop(tmp_path):
    """3 is not a stop on the user -- nobody owes the round anything -- so it
    clears the told-once state exactly as CLEAR does, and the next real stop
    is told again."""
    state = tmp_path / "notice.json"
    c = _Client()
    assert gate.notify_stall("s1", _summary("d1"), gate.WAITING, "start",
                             client=c, state_path=state) == "posted"
    assert gate.notify_stall("s1", None, gate.ROUND_NOT_OPEN, "start",
                             client=c, state_path=state) == "cleared"
    assert len(c.posts) == 1                      # nothing told for 3
    assert gate.notify_stall("s1", _summary("d1"), gate.WAITING, "start",
                             client=c, state_path=state) == "posted"


# --------------------------------------------------------------------------- #
# the workflow: exit 3 is the session's, everything else is a person's
# --------------------------------------------------------------------------- #
WORKER = Path(__file__).resolve().parents[1] / "src/claude_launcher/workflows/v2/improv-worker-v2.yaml"


def _compiled():
    from claude_launcher.cflow2 import layers

    return layers.load("improv-worker-v2")


def test_the_undecidable_branch_sends_exit_three_to_the_round_opener():
    """The workflow must read the exit code it was given. 3 goes to
    plan-round-open (which opens the round and continues from the plan);
    anything else keeps 규칙 1's person ask.

    Read as yaml structure, not a text window: claunch-az237.14.1 wrapped each
    side in try/catch + cond, and the nested ``else: []`` it added moved the
    top-level else past a fixed character window (claunch-52zhs). The
    runtime routing (probe exit 2 -> plan-wait-unclear, exit 3 ->
    plan-round-open) is driven through the engine in
    ``tests/test_cflow2_improv_worker.py`` (``_round_unclear``)."""
    # the engine's own loader: plain yaml.safe_load reads the key ``on`` as True
    from claude_launcher.cflow2.frontend import _load_yaml

    wait = _find_node(_load_yaml(WORKER.read_text(encoding="utf-8"), str(WORKER)), "plan-wait")
    assert wait is not None, "no node with id plan-wait"
    cond = wait["on"]["undecidable"]["cond"]
    assert len(cond) == 2, cond
    first, rest = cond
    assert first["if"] == "$result['plan-wait'].value.exit == 3"
    then = first["then"]
    # the exit-3 side tries the opener first; a person only if it fails
    assert "plan-round-open" in _refs(then["try"])
    assert "plan-wait-unclear" not in _refs(then["try"])
    # the else side still holds the person ask, and never the opener
    assert set(rest) == {"else"}, rest
    assert "plan-wait-unclear" in _refs(rest["else"])
    assert "plan-round-open" not in _refs(rest["else"])


def _find_node(tree, node_id):
    """The first mapping in ``tree`` whose ``id`` is ``node_id``."""
    if isinstance(tree, dict):
        if tree.get("id") == node_id:
            return tree
        children = tree.values()
    elif isinstance(tree, list):
        children = tree
    else:
        return None
    for child in children:
        found = _find_node(child, node_id)
        if found is not None:
            return found
    return None


def _refs(tree):
    """Every string leaf under ``tree`` -- the node labels a branch reaches."""
    if isinstance(tree, str):
        return {tree}
    if isinstance(tree, dict):
        return set().union(*(_refs(v) for v in tree.values())) if tree else set()
    if isinstance(tree, list):
        return set().union(*(_refs(v) for v in tree)) if tree else set()
    return set()


def test_the_opener_opens_the_round_and_returns_to_the_plan():
    chart = _compiled()
    opener = [n for n in chart.nodes.values() if n.label == "plan-round-open"]
    assert len(opener) == 1, [n.id for n in opener]
    assert opener[0].type == "task"


def test_the_opener_carries_its_two_outcomes():
    """`unclear` is the one exit that still goes to a person: the opener could
    not open the round either (an old daemon, a refused write)."""
    text = WORKER.read_text(encoding="utf-8")
    at = text.index("  plan-round-open:")
    task = text[at:at + 2200]
    assert "ok:" in task and "unclear:" in task
    assert 'run: "str"' in task or "run: str" in task


def test_the_opener_does_not_ask_the_user():
    """The whole point of claunch-cmiw7: this branch never stands a person up."""
    text = WORKER.read_text(encoding="utf-8")
    at = text.index("  plan-round-open:")
    task = text[at:text.index("  plan-wait-unclear:")]
    assert "ask:" not in task
    assert "otherwise: human" not in task


def test_the_gate_contract_the_probe_depends_on_is_unchanged():
    """The probe line, the poll and the undecided budget are what make this
    branch reachable at all; a change there silently disables it."""
    text = WORKER.read_text(encoding="utf-8")
    at = text.index("id: plan-wait\n")
    wait = text[at:at + 600]
    assert "probe: [claunch, gate, plan-waiting, --scope, start, --notify]" in wait
    assert "poll: 30" in wait
    assert "undecided_max: 3" in wait
