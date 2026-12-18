"""The work board (daemon/workboard.py, claunch-7oy1d).

The board gives one row per open top-level beads issue (epic) or per session
tree without an issue, and each row carries a list of ``events`` built from
the daemon's own records (the page lays them out as a time-flow graph). What
these tests pin:

* rows are the open epics (and session trees), child issues nest under their
  root through ``parent-child`` edges, and progress counts them;
* a session is linked to an issue by ``sdef.issue``, task refs, assignee or
  a pin; a pin promotes its row and rides as a ``pin`` event;
* the row's ``issue_edges`` carry the row's issue graph (parent-child and
  dependency edges, with missing parent links synthesized), an issue event
  names its ``parent_issue``, a session event lists its linked ``issues``
  and a pin event names its ``pin_issue``, so the page can draw the flow;
* wait relations come from beads ``blocks`` edges (from waits on to): an
  issue event names its open ``waits_on`` blockers and its active ``waiters``
  (``sync`` when it waits on two or more, ``bottleneck`` when two or more
  wait it), closed issues and closed blockers drop out, and the row lists its
  ``waits`` (with ``to_in_row`` for the canvas) and ``bottlenecks``;
* an open issue an agent session created (``created_by`` names a session)
  that belongs to no row -- unassigned, not in progress, not under a row --
  rides the creating session's event as ``created_issues`` so it shows in
  that session's flow and detail card;
* decisions (gates, requests, QA, asks, nudges), plans, threads, mesh
  messages and sessions all become events of the common shape;
* a live session's decision counts on the row's ``needs_user``; a session
  that is no longer running marks its decision ``parked``;
* decisions waiting on the user on an interested (pinned) row or the event
  itself pinned are ``interested`` and repeated in the board's
  ``attention`` list;
* every source is read from the daemon's own records, and the routes answer.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import workboard
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.session import DeadSession
from claude_launcher.daemon.work_favorites import FavoriteError, FavoriteStore
from claude_launcher.daemon.work_pins import PinError, PinStore

BEARER = {"Authorization": "Bearer sekrit"}
NOW = 2_000_000_000.0


def S(name, parent=None, category="running", status="idle", **kw):
    return {"name": name, "parent": parent, "category": category, "status": status, **kw}


def D(key, session, kind="gate", opened=NOW - 60, **kw):
    return {"key": key, "kind": kind, "session": session, "title": key,
            "opened_at": opened, "urgent": False, "for_parent": False, **kw}


def ISSUE(iid, **kw):
    return {
        "id": iid,
        "title": kw.pop("title", iid),
        "status": kw.pop("status", "open"),
        "priority": kw.pop("priority", 2),
        "issue_type": kw.pop("issue_type", "task"),
        "assignee": kw.pop("assignee", ""),
        "updated_at": kw.pop("updated_at", NOW - 100),
        "board": kw.pop("board", "claunch"),
        **kw,
    }


# --------------------------------------------------------------------------- #
# the matrix
# --------------------------------------------------------------------------- #


def test_rows_are_open_epics_with_children_sessions_and_progress():
    board = workboard.build(
        [S("s1", issue="c-1", status="busy", task_line="do it"),
         S("s1-a", "s1", status="idle", issue="c-2")],
        [],
        issues=[ISSUE("c-0", title="epic", issue_type="epic"),
                ISSUE("c-1", title="child one", status="in_progress"),
                ISSUE("c-2", title="child two", status="closed"),
                ISSUE("c-3", title="unrelated epic", issue_type="epic")],
        edges=[{"from": "c-1", "to": "c-0", "type": "parent-child"},
               {"from": "c-2", "to": "c-0", "type": "parent-child"}],
        now=NOW)
    assert [r["id"] for r in board["rows"]] == ["c-0"]
    row = board["rows"][0]
    assert row["kind"] == "epic" and row["issue"]["title"] == "epic"
    assert row["progress"] == {"total": 2, "done": 1, "current": 1, "percent": 50}
    kinds = {}
    for e in row["events"]:
        kinds.setdefault(e["kind"], []).append(e)
    assert {e["session"] for e in kinds["session"]} == {"s1", "s1-a"}
    assert {e["issue_id"] for e in kinds["issue"]} == {"c-1", "c-2"}
    assert all(e["issue"] == "c-0" for e in row["events"])
    assert kinds["session"][0]["input"] is True
    assert row["live"] == 2 and row["busy"] == 1
    # the flow edges and links the page draws
    assert {(e["from"], e["to"], e["type"]) for e in row["issue_edges"]} == {
        ("c-1", "c-0", "parent-child"), ("c-2", "c-0", "parent-child")}
    assert {e["issue_id"]: e["parent_issue"] for e in kinds["issue"]} == {
        "c-1": "c-0", "c-2": "c-0"}
    assert {e["session"]: e["issues"] for e in kinds["session"]} == {
        "s1": ["c-1"], "s1-a": ["c-2"]}


def test_issue_edges_keep_dependencies_and_synthesize_missing_parents():
    board = workboard.build(
        [S("s1", issue="c-1")], [],
        issues=[ISSUE("c-0", issue_type="epic"),
                ISSUE("c-1", parent="c-0", status="in_progress"),
                ISSUE("c-2", parent="c-1", status="in_progress"),
                ISSUE("out", issue_type="epic")],
        edges=[{"from": "c-2", "to": "c-0", "type": "blocks"},
               {"from": "c-2", "to": "out", "type": "related"}],
        now=NOW)
    row = next(r for r in board["rows"] if r["id"] == "c-0")
    edges = {(e["from"], e["to"], e["type"]) for e in row["issue_edges"]}
    assert ("c-2", "c-0", "blocks") in edges
    assert ("c-1", "c-0", "parent-child") in edges      # synthesized from parent
    assert ("c-2", "c-1", "parent-child") in edges
    # an edge leaving the row's issue set is not on the row
    assert all(e["to"] != "out" and e["from"] != "out" for e in row["issue_edges"])
    events = {e["issue_id"]: e for e in row["events"] if e["kind"] == "issue"}
    assert events["c-2"]["parent_issue"] == "c-1"


def test_waits_sync_and_bottlenecks_from_blocks_edges():
    board = workboard.build(
        [S("s1", issue="e-1", status="busy"), S("s2", issue="e-2", status="busy"),
         S("s3", issue="e-3", status="busy"), S("s6", issue="e-6", status="busy")],
        [],
        issues=[
            ISSUE("e-0", title="epic", issue_type="epic", status="in_progress"),
            ISSUE("e-1", parent="e-0", status="in_progress", assignee="s1"),
            ISSUE("e-2", parent="e-0", status="in_progress", assignee="s2"),
            ISSUE("e-3", parent="e-0", status="in_progress", assignee="s3"),
            ISSUE("e-4", parent="e-0", status="closed"),
            ISSUE("e-5", parent="e-0", status="open"),
            ISSUE("e-6", parent="e-0", status="open", assignee="s6"),
            ISSUE("out", title="outside blocker", status="open"),
        ],
        edges=[
            {"from": "e-1", "to": "e-0", "type": "parent-child"},
            {"from": "e-2", "to": "e-0", "type": "parent-child"},
            {"from": "e-3", "to": "e-0", "type": "parent-child"},
            {"from": "e-4", "to": "e-0", "type": "parent-child"},
            {"from": "e-5", "to": "e-0", "type": "parent-child"},
            {"from": "e-6", "to": "e-0", "type": "parent-child"},
            {"from": "e-1", "to": "e-2", "type": "blocks"},
            {"from": "e-2", "to": "e-3", "type": "blocks"},
            {"from": "e-5", "to": "e-2", "type": "blocks"},
            {"from": "e-5", "to": "e-3", "type": "blocks"},
            {"from": "e-5", "to": "e-4", "type": "blocks"},
            {"from": "e-5", "to": "out", "type": "blocks"},
            {"from": "e-6", "to": "e-3", "type": "blocks"},
        ],
        now=NOW)
    row = next(r for r in board["rows"] if r["id"] == "e-0")
    ev = {e["issue_id"]: e for e in row["events"] if e["kind"] == "issue"}
    # waiting on one open blocker; a closed blocker drops out
    assert [b["id"] for b in ev["e-1"]["waits_on"]] == ["e-2"]
    assert ev["e-1"]["waiting"] and not ev["e-1"]["sync"]
    assert ev["e-1"]["waiter_count"] == 0 and not ev["e-1"]["bottleneck"]
    # waiting on three open blockers (one outside the row) is synchronisation
    assert [b["id"] for b in ev["e-5"]["waits_on"]] == ["e-2", "e-3", "out"]
    assert ev["e-5"]["waiting"] and ev["e-5"]["sync"]
    assert ev["e-5"]["waits_on"][2]["row"] == "out"
    # two and three active waiters make a bottleneck; the closed issue has none
    assert ev["e-2"]["bottleneck"] and ev["e-2"]["waiter_count"] == 2
    assert [w["id"] for w in ev["e-2"]["waiters"]] == ["e-1", "e-5"]
    assert ev["e-3"]["bottleneck"] and ev["e-3"]["waiter_count"] == 3
    assert [w["id"] for w in ev["e-3"]["waiters"]] == ["e-2", "e-5", "e-6"]
    assert not ev["e-4"]["waiting"] and not ev["e-4"]["bottleneck"]
    assert ev["e-4"]["waits_on"] == [] and ev["e-4"]["waiters"] == []
    # row summary: waits keep the external blocker, drop the closed one
    waits = {(w["from"], w["to"]): w for w in row["waits"]}
    assert set(waits) == {
        ("e-1", "e-2"), ("e-2", "e-3"), ("e-5", "e-2"),
        ("e-5", "e-3"), ("e-5", "out"), ("e-6", "e-3")}
    assert waits[("e-1", "e-2")]["to_in_row"] is True
    assert waits[("e-5", "out")]["to_in_row"] is False
    assert waits[("e-5", "out")]["to_row"] == "out"
    assert [(b["id"], b["waiter_count"]) for b in row["bottlenecks"]] == [
        ("e-3", 3), ("e-2", 2)]
    assert row["counts"]["waiting"] == 4
    assert row["counts"]["bottlenecks"] == 2
    assert board["counts"]["waiting_issues"] == 4
    assert board["counts"]["bottlenecks"] == 2


def test_compute_groups_picks_best_session_subset_by_explained_priority():
    sources = {
        "e1": {"creator": ["A", "B", "C"], "thread": [], "working": []},
        "e2": {"creator": ["A", "B", "D"], "thread": [], "working": []},
        "e3": {"creator": ["A", "E"], "thread": [], "working": []},
    }
    result = workboard.compute_groups(sources, mode="creator")
    assert result["selected"] == "creator"
    assert len(result["groups"]) == 1
    group = result["groups"][0]
    # {A,B} explains 2/3 + 2/3 = 1.333, ahead of {A}'s 1/3 + 1/3 + 1/2.
    assert group["key"] == ["A", "B"] and group["sessions"] == ["A", "B"]
    assert group["row_ids"] == ["e1", "e2"]
    assert group["source"] == "creator"
    assert group["purity"] == round(4 / 6, 4)
    assert set(result["assignment"]) == {"e1", "e2"}
    # The key stays stable when the source sets list their sessions in a
    # different order: the session tuple is unordered.
    swapped = {
        key: {"creator": list(reversed(value["creator"])), "thread": [], "working": []}
        for key, value in sources.items()
    }
    again = workboard.compute_groups(swapped, mode="creator")
    assert [g["key"] for g in again["groups"]] == [["A", "B"]]


def test_compute_groups_min_purity_full_tuple_and_auto_mode():
    # Subset {A} is the only shared key, but each row's overlap is 1/3.
    loose = {
        "e1": {"creator": ["A", "B", "C"], "thread": [], "working": []},
        "e2": {"creator": ["A", "D", "E"], "thread": [], "working": []},
    }
    got = workboard.compute_groups(loose, mode="creator")
    assert [(g["key"], g["row_ids"]) for g in got["groups"]] == [(["A"], ["e1", "e2"])]
    strict = workboard.compute_groups(loose, mode="creator", min_purity=0.5)
    assert strict["groups"] == [] and strict["assignment"] == {}
    # A tuple longer than the subset cap is also a candidate as a whole.
    full = {
        "e1": {"creator": [f"s{i}" for i in range(5)], "thread": [], "working": []},
        "e2": {"creator": [f"s{i}" for i in range(5)], "thread": [], "working": []},
    }
    got_full = workboard.compute_groups(full, mode="creator")
    assert got_full["groups"][0]["key"] == [f"s{i}" for i in range(5)]
    assert got_full["groups"][0]["purity"] == 1.0
    # Auto evaluates every source and picks the one that groups the most rows.
    mixed = {
        "e1": {"creator": [], "thread": ["s1", "s2"], "working": ["s1", "s2"]},
        "e2": {"creator": [], "thread": ["s1", "s2"], "working": ["s1", "s2"]},
    }
    auto = workboard.compute_groups(mixed, mode="auto")
    assert auto["requested"] == "auto"
    assert auto["selected"] == "thread"
    assert auto["metrics"]["creator"]["assigned"] == 0
    assert auto["metrics"]["thread"]["assigned"] == 2
    assert auto["metrics"]["thread"]["avg_purity"] == 1.0
    assert auto["groups"][0]["source"] == "thread"
    assert auto["groups"][0]["row_ids"] == ["e1", "e2"]


def test_rows_carry_virtual_groups_from_creators_and_threads():
    board = workboard.build(
        [S("s1", issue="e-1", status="busy"), S("s2", issue="e-2", status="busy")],
        [],
        issues=[
            ISSUE("e-1", title="first", created_by="s7", status="in_progress",
                  assignee="s1"),
            ISSUE("e-2", title="second", created_by="s7", status="in_progress",
                  assignee="s2"),
        ],
        now=NOW)
    assert board["grouping"]["requested"] == "auto"
    assert board["grouping"]["selected"] == "creator"
    assert board["counts"]["groups"] == 1
    assert len(board["groups"]) == 1
    group = board["groups"][0]
    assert group["key"] == ["s7"] and group["source"] == "creator"
    assert group["row_ids"] == ["e-1", "e-2"]
    assert group["counts"]["rows"] == 2 and group["counts"]["live"] == 2
    assert group["pinned"] is False
    for row in board["rows"]:
        assert row["group"]["id"] == group["id"]
        assert row["group"]["sessions"] == ["s7"]
    # An explicit mode that finds no key leaves rows standalone.
    other = workboard.build(
        [S("s1", issue="e-1"), S("s2", issue="e-2")], [],
        issues=[ISSUE("e-1", created_by="s7"), ISSUE("e-2", created_by="s7")],
        now=NOW, group_mode="working")
    assert other["grouping"]["selected"] == "working"
    assert other["groups"] == []
    assert all(r["group"] is None for r in other["rows"])
    # Thread participants supply a key when creator sets do not.
    threaded = workboard.build(
        [S("s1", issue="e-1"), S("s2", issue="e-2")], [],
        issues=[ISSUE("e-1"), ISSUE("e-2")],
        threads=[{"id": "t1", "session": "s1", "issues": ["e-1"],
                  "participants": ["s1", "s3"]},
                 {"id": "t2", "session": "s2", "issues": ["e-2"],
                  "participants": ["s2", "s3"]}],
        now=NOW, group_mode="thread")
    assert [(g["key"], g["row_ids"]) for g in threaded["groups"]] == [
        (["s3"], ["e-1", "e-2"])]


def test_session_filter_keeps_related_groups_and_their_rows():
    sessions = [S("s1", issue="e-1", status="busy"), S("s2", issue="e-2", status="busy"),
                S("s3", issue="e-3", status="busy"), S("s4", issue="e-4", status="busy"),
                S("s9", issue="e-9", status="busy")]
    issues = [
        ISSUE("e-1", created_by="s7", status="in_progress", assignee="s1"),
        ISSUE("e-2", created_by="s7", status="in_progress", assignee="s2"),
        ISSUE("e-3", created_by="s8", status="in_progress", assignee="s3"),
        ISSUE("e-4", created_by="s8", status="in_progress", assignee="s4"),
        ISSUE("e-9", created_by="s9", status="in_progress", assignee="s9"),
    ]
    full = workboard.build(sessions, [], issues=issues, now=NOW,
                           group_mode="creator")
    assert {tuple(g["key"]) for g in full["groups"]} == {("s7",), ("s8",)}
    # the creator in the group key sees that group only
    by_creator = workboard.build(sessions, [], issues=issues, now=NOW,
                                 group_mode="creator", session="s7")
    assert by_creator["session"] == "s7"
    assert [(g["key"], g["row_ids"]) for g in by_creator["groups"]] == [
        (["s7"], ["e-1", "e-2"])]
    assert [r["id"] for r in by_creator["rows"]] == ["e-1", "e-2"]
    assert by_creator["counts"]["groups"] == 1
    assert by_creator["counts"]["rows"] == 2
    # a session on a member row is related even when it is not in the group key
    by_worker = workboard.build(sessions, [], issues=issues, now=NOW,
                                group_mode="creator", session="s1")
    assert [(g["key"], g["row_ids"]) for g in by_worker["groups"]] == [
        (["s7"], ["e-1", "e-2"])]
    assert [r["id"] for r in by_worker["rows"]] == ["e-1", "e-2"]
    # a session with no group gets an empty board
    none = workboard.build(sessions, [], issues=issues, now=NOW,
                           group_mode="creator", session="nobody")
    assert none["groups"] == [] and none["rows"] == []
    assert none["counts"]["groups"] == 0 and none["counts"]["rows"] == 0


def test_agent_created_issues_belong_to_no_row_ride_creator_session_event():
    board = workboard.build(
        [S("s9", issue="row-1", status="busy"), S("s1", status="busy")], [],
        issues=[
            ISSUE("row-1", title="kept row", status="in_progress", assignee="s9"),
            ISSUE("lost-1", title="lost one", created_by="s9", created_at=NOW - 500),
            ISSUE("epic-1", title="lost epic", issue_type="epic",
                  created_by="s9", created_at=NOW - 400),
            ISSUE("child-1", title="lost child", parent="epic-1",
                  created_by="s9", created_at=NOW - 300),
            ISSUE("lost-assigned", title="assigned to session", created_by="s9",
                  assignee="s1", created_at=NOW - 200),
            ISSUE("lost-closed", title="closed", status="closed",
                  created_by="s9", created_at=NOW - 100),
            ISSUE("lost-user", title="human filed", created_by="yusanghyun",
                  created_at=NOW - 50),
            ISSUE("lost-progress", title="in progress", status="in_progress",
                  created_by="s9", created_at=NOW - 20),
        ],
        now=NOW)
    # an issue assigned to a session or in progress has a row of its own
    row_ids = {r["id"] for r in board["rows"]}
    assert "lost-assigned" in row_ids and "lost-progress" in row_ids
    assert "lost-1" not in row_ids
    row = next(r for r in board["rows"] if r["id"] == "row-1")
    sev = next(e for e in row["events"]
               if e["kind"] == "session" and e["session"] == "s9")
    refs = sev["created_issues"]
    # newest filing first; issues assigned to a session, in progress or closed
    # and human filings are not in the list
    assert [i["id"] for i in refs] == ["child-1", "epic-1", "lost-1"]
    first = refs[0]
    assert first["created_by"] == "s9"
    assert first["root"] == "epic-1" and first["status"] == "open"
    assert first["parent"] == "epic-1"
    assert first["created_at"] < NOW and first["assignee"] == ""
    assert first["title"] == "lost child" and first["issue_type"] == "task"
    assert "unclaimed" not in board and "unclaimed" not in board["counts"]
    # the creator session without created issues carries an empty list
    s1rows = [e for r in board["rows"] for e in r["events"]
              if e["kind"] == "session" and e["session"] == "s1"]
    assert s1rows and all(e["created_issues"] == [] for e in s1rows)
    # project filter keeps only that project's rows, so another project's
    # session event never shows s9's default-project issues
    other = workboard.build(
        [S("s2", issue="row-other", status="busy", project="other")], [],
        issues=[ISSUE("row-other", status="in_progress", assignee="s2"),
                ISSUE("lost-1", title="lost one", created_by="s9")],
        now=NOW, project="other")
    assert [r["id"] for r in other["rows"]] == ["row-other"]
    assert all(e.get("created_issues") in (None, [])
               for r in other["rows"] for e in r["events"])


def test_row_activity_metrics_cover_span_and_active_days():
    board = workboard.build(
        [S("s1", issue="a-1", status="busy")], [],
        issues=[
            ISSUE("a-0", issue_type="epic", status="in_progress",
                  created_at=NOW - 10 * 86400, updated_at=NOW - 100),
            ISSUE("a-1", parent="a-0", status="in_progress", updated_at=NOW - 100),
            ISSUE("a-2", parent="a-0", status="closed", updated_at=NOW - 8 * 86400),
            ISSUE("a-3", parent="a-0", status="closed", updated_at=NOW - 6 * 86400),
            ISSUE("a-4", parent="a-0", status="closed", updated_at=NOW - 4 * 86400),
        ],
        edges=[
            {"from": "a-1", "to": "a-0", "type": "parent-child"},
            {"from": "a-2", "to": "a-0", "type": "parent-child"},
            {"from": "a-3", "to": "a-0", "type": "parent-child"},
            {"from": "a-4", "to": "a-0", "type": "parent-child"},
        ],
        now=NOW)
    row = next(r for r in board["rows"] if r["id"] == "a-0")
    assert row["first_activity_at"] == NOW - 10 * 86400
    assert row["last_activity_at"] == NOW - 100
    assert row["activity_span"] == (10 * 86400 - 100)
    assert row["active_days"] == 4
    assert row["activity_count"] == 4


def test_interested_decisions_are_listed_in_attention():
    board = workboard.build(
        [S("s1", issue="c-1", status="busy"), S("s2", issue="c-2", status="busy"),
         S("s3", issue="c-3", category="hold")],
        [D("gate:g1", "s1"), D("gate:g2", "s2"), D("gate:g3", "s1", for_parent=True),
         D("gate:g9", "s3")],
        issues=[ISSUE("c-1", issue_type="epic"), ISSUE("c-2", issue_type="epic"),
                ISSUE("c-3", issue_type="epic")],
        pins=[{"session": "s1", "issue": "c-1", "note": "", "at": NOW}],
        now=NOW)
    rows = {r["id"]: r for r in board["rows"]}
    assert rows["c-1"]["pinned"] and not rows["c-2"]["pinned"]
    g1 = next(e for e in rows["c-1"]["events"] if e["id"] == "gate:g1")
    g2 = next(e for e in rows["c-2"]["events"] if e["id"] == "gate:g2")
    gp = next(e for e in rows["c-1"]["events"] if e["id"] == "gate:g3")
    pin = next(e for e in rows["c-1"]["events"] if e["kind"] == "pin")
    assert g1["interested"] is True and g2["interested"] is False
    assert gp["interested"] is True      # on the pinned row, but not a user wait
    assert pin["pin_issue"] == "c-1"
    attention = board["attention"]
    assert [(a["row_id"], a["event_id"]) for a in attention] == [("c-1", "gate:g1")]
    assert board["counts"]["interested_waiting"] == 1
    assert attention[0]["kind"] == "gate" and attention[0]["row_issue"] == "c-1"
    # a pinned event on an unpinned row is interested too
    board2 = workboard.build(
        [S("s2", issue="c-2", status="busy")], [D("gate:g2", "s2")],
        issues=[ISSUE("c-2", issue_type="epic")], pins=[], now=NOW)
    ev = next(e for e in board2["rows"][0]["events"] if e["id"] == "gate:g2")
    assert ev["interested"] is False and board2["attention"] == []


def test_a_pin_promotes_its_row_and_is_an_event():
    board = workboard.build(
        [S("s1"), S("s2", issue="c-9")],
        [],
        issues=[ISSUE("c-0", title="watched", issue_type="epic", status="open"),
                ISSUE("c-9", title="mine", issue_type="epic", status="in_progress")],
        pins=[{"session": "s1", "issue": "c-0", "note": "컨트리뷰트", "at": NOW - 5}],
        now=NOW)
    rows = {r["id"]: r for r in board["rows"]}
    assert board["rows"][0]["id"] == "c-0" and rows["c-0"]["pinned"]
    ev = next(e for e in rows["c-0"]["events"] if e["kind"] == "pin")
    assert ev["pinned"] and ev["note"] == "컨트리뷰트" and ev["session"] == "s1"
    assert ev["issue"] == "c-0"


def test_a_pin_on_an_unknown_issue_still_gets_a_row():
    board = workboard.build(
        [S("s1")], [], issues=[], pins=[
            {"session": "s1", "issue": "other-1", "note": "", "at": NOW}], now=NOW)
    (row,) = board["rows"]
    assert row["id"] == "other-1" and row["pinned"] and row["issue"] is None
    assert any(e["kind"] == "pin" for e in row["events"])


def test_favorites_weight_rows_sort_and_flag_events():
    board = workboard.build(
        [S("s1", issue="c-1", status="busy"), S("s2", issue="c-2", status="busy"),
         S("s3", issue="c-3", status="busy")],
        [D("gate:g1", "s1"), D("gate:g2", "s2"), D("gate:g3", "s2")],
        issues=[ISSUE("c-1", issue_type="epic"), ISSUE("c-2", issue_type="epic"),
                ISSUE("c-3", issue_type="epic")],
        favorites=[
            {"kind": "event", "row_id": "c-1", "event_id": "gate:g1",
             "title": "g1", "at": NOW},
            {"kind": "event", "row_id": "c-2", "event_id": "gate:g2",
             "title": "g2", "at": NOW - 5},
            {"kind": "event", "row_id": "c-2", "event_id": "gate:g3",
             "title": "g3", "at": NOW - 4},
            {"kind": "row", "row_id": "c-3", "event_id": "", "title": "",
             "at": NOW - 10},
            # an event id the page builds after the board read (message stack)
            {"kind": "event", "row_id": "c-1", "event_id": "msgstack:s1|s2",
             "title": "a ↔ b", "at": NOW - 2},
        ],
        now=NOW)
    assert [r["id"] for r in board["rows"]] == ["c-3", "c-1", "c-2"]
    rows = {r["id"]: r for r in board["rows"]}
    assert rows["c-3"]["favorite"] is True
    assert rows["c-3"]["favorite_weight"] == 3.0
    assert rows["c-3"]["favorite_at"] == NOW - 10
    assert rows["c-2"]["favorite"] is False
    assert rows["c-2"]["favorite_weight"] == 2.0
    assert rows["c-2"]["favorite_at"] == NOW - 4
    assert rows["c-1"]["favorite"] is False
    assert rows["c-1"]["favorite_weight"] == 2.0
    assert rows["c-1"]["favorite_at"] == NOW
    g1 = next(e for e in rows["c-1"]["events"] if e["id"] == "gate:g1")
    assert g1["favorite"] is True and g1["favorite_at"] == NOW
    for e in rows["c-1"]["events"]:
        if e["id"] != "gate:g1":
            assert e["favorite"] is False
    assert {e["id"] for e in rows["c-2"]["events"] if e["favorite"]} == {
        "gate:g2", "gate:g3"}
    assert board["counts"]["favorite_rows"] == 1
    assert board["counts"]["favorite_events"] == 4
    fav = board["favorites"]
    assert [r["id"] for r in fav["rows"]] == ["c-3"]
    assert {e["event_id"] for e in fav["events"]} == {
        "gate:g1", "gate:g2", "gate:g3", "msgstack:s1|s2"}
    assert fav["events"][0]["event_id"] == "gate:g1"


def test_row_favorite_outweighs_event_favorites_and_breaks_ties_by_time():
    board = workboard.build(
        [S("s1", issue="c-1"), S("s2", issue="c-2"), S("s3", issue="c-3")],
        [],
        issues=[ISSUE("c-1", issue_type="epic"), ISSUE("c-2", issue_type="epic"),
                ISSUE("c-3", issue_type="epic")],
        favorites=[
            {"kind": "row", "row_id": "c-1", "at": NOW - 50},
            {"kind": "row", "row_id": "c-2", "at": NOW - 10},
            {"kind": "event", "row_id": "c-3", "event_id": "issue:c-3",
             "at": NOW - 1},
        ],
        now=NOW)
    assert [r["id"] for r in board["rows"]] == ["c-2", "c-1", "c-3"]
    rows = {r["id"]: r for r in board["rows"]}
    # the row favorite (3) stays ahead of one event favorite (1)
    assert rows["c-2"]["favorite_weight"] == 3.0
    assert rows["c-1"]["favorite_weight"] == 3.0
    assert rows["c-3"]["favorite_weight"] == 1.0


def test_favorite_store_roundtrip_updates_and_limits(tmp_path, monkeypatch):
    from claude_launcher.daemon import work_favorites

    path = tmp_path / "work_favorites.json"
    store = FavoriteStore(path)
    row = store.add_row("c-1", now=100.0)
    assert row["kind"] == "row" and row["at"] == 100.0 and row["event_id"] == ""
    assert store.add_row("c-1", now=200.0)["at"] == 100.0
    ev = store.add_event("c-1", "gate:g1", "  my   gate  ", now=150.0)
    assert ev["kind"] == "event" and ev["title"] == "my gate" and ev["at"] == 150.0
    again = store.add_event("c-1", "gate:g1", "renamed", now=300.0)
    assert again["title"] == "renamed" and again["at"] == 150.0
    assert {f["kind"] for f in FavoriteStore(path).list()} == {"row", "event"}
    assert store.remove_event("c-1", "gate:g1") is True
    assert store.remove_event("c-1", "gate:g1") is False
    assert store.remove_row("c-1") is True
    assert store.remove_row("c-1") is False
    for bad in ("", "x" * 500, None):
        try:
            store.add_row(bad)
        except FavoriteError:
            pass
        else:
            raise AssertionError(f"accepted row id {bad!r}")
    try:
        store.add_event("c-1", "")
    except FavoriteError:
        pass
    else:
        raise AssertionError("accepted an empty event id")
    monkeypatch.setattr(work_favorites, "MAX_FAVORITES", 2)
    store.add_row("c-1")
    store.add_row("c-2")
    try:
        store.add_row("c-3")
    except FavoriteError as exc:
        assert "at most 2" in str(exc)
    else:
        raise AssertionError("accepted more favorites than the cap")


def test_decisions_are_events_on_the_sessions_row_live_and_parked():
    board = workboard.build(
        [S("s1", issue="c-1", status="busy"), S("s9", issue="c-9", category="hold")],
        [D("gate:g1", "s1", kind="gate", opened=NOW - 100, options=["yes"]),
         D("ask:th:m", "s1", kind="ask", opened=NOW - 50),
         D("gate:g9", "s9", kind="gate"),
         D("gate:parent", "s1", kind="gate", for_parent=True)],
        issues=[ISSUE("c-1", issue_type="epic"), ISSUE("c-9", issue_type="epic")],
        now=NOW)
    rows = {r["id"]: r for r in board["rows"]}
    r1, r9 = rows["c-1"], rows["c-9"]
    assert r1["needs_user"] == 2 and r9["needs_user"] == 0 and r9["parked"] == 1
    live = {e["id"] for e in r1["events"] if e["needs_user"] and not e["parked"]}
    assert live == {"gate:g1", "ask:th:m"}
    parent = next(e for e in r1["events"] if e["id"] == "gate:parent")
    assert parent["for_parent"] and not parent["needs_user"]
    parked = next(e for e in r9["events"] if e["id"] == "gate:g9")
    assert parked["parked"] and parked["needs_user"]
    g1 = next(e for e in r1["events"] if e["id"] == "gate:g1")
    assert g1["options"] == ["yes"] and g1["href"] == "#/s/s1"
    # a live wait sorts ahead of a parked one
    assert board["rows"][0]["id"] == "c-1"


def test_a_session_tree_without_an_issue_is_its_own_row():
    board = workboard.build(
        [S("r", task_line="no issue work", project="claunch"), S("r-a", "r", status="busy")],
        [D("gate:g", "r-a")], now=NOW)
    (row,) = board["rows"]
    assert row["kind"] == "session" and row["id"] == "session:r"
    assert row["title"] == "no issue work" and row["needs_user"] == 1
    assert {e["session"] for e in row["events"] if e["kind"] == "session"} == {"r", "r-a"}


def test_a_child_session_without_an_issue_inherits_its_parents_row():
    board = workboard.build(
        [S("r", issue="c-1"), S("r-a", "r")], [],
        issues=[ISSUE("c-1", issue_type="epic")], now=NOW)
    (row,) = board["rows"]
    assert row["id"] == "c-1"
    assert {e["session"] for e in row["events"] if e["kind"] == "session"} == {"r", "r-a"}


def test_plan_thread_message_and_nudge_become_events_on_the_row():
    board = workboard.build(
        [S("s1", issue="c-1")],
        [],
        issues=[ISSUE("c-1", issue_type="epic")],
        plans={"s1": {"title": "내 계획", "issue": "c-1", "steps": 4, "done": 2,
                      "waiting": 1, "blocked": 0, "closable": False,
                      "updated_at": NOW - 10}},
        threads=[{"id": "th-abcdef", "session": "s1", "title": "논의", "status": "open",
                  "topic": "주제", "excerpt": "마지막 말",
                  "updated_at": "2026-12-17T00:00:00Z",
                  "open_asks": 1, "open_ask_id": "m-1", "issues": ["c-1"]}],
        messages=[{"id": "msg-1", "mesh": "dev", "from": "s1", "to": ["s2"],
                   "type": "say", "body": "hello", "at": NOW - 20, "sessions": ["s1"]}],
        nudges=[{"id": "n-1", "session": "s1", "status": "pending", "workflow": "improv",
                 "message": "결정해 주세요", "items": ["coding-approval"],
                 "opened": NOW - 30}],
        now=NOW)
    row = board["rows"][0]
    by_kind = {e["kind"]: e for e in row["events"]}
    assert by_kind["plan"]["needs_user"] and by_kind["plan"]["steps"] == 4
    assert by_kind["thread"]["href"] == "#/threads/tree/th-abcdef"
    assert by_kind["message"]["mesh"] == "dev" and by_kind["message"]["from_"] == "s1"
    assert by_kind["nudge"]["needs_user"] and "coding-approval" in by_kind["nudge"]["detail"]
    assert row["needs_user"] == 2  # the plan's waiting decision and the nudge


def test_project_filter_keeps_rows_of_that_project_and_lists_all_projects():
    board = workboard.build(
        [S("a", issue="c-1", project="claunch"), S("b", issue="c-2", project="gds6")],
        [], issues=[ISSUE("c-1", issue_type="epic"), ISSUE("c-2", issue_type="epic")],
        now=NOW, project="claunch")
    assert [r["id"] for r in board["rows"]] == ["c-1"]
    assert board["projects"] == ["claunch", "gds6"]


def test_finished_sessions_are_not_read():
    board = workboard.build(
        [S("r"), S("k", category="killed"), S("a", category="archived")], [], now=NOW)
    assert [e["session"] for e in board["rows"][0]["events"] if e["kind"] == "session"] == ["r"]


# --------------------------------------------------------------------------- #
# decision sources (unchanged collectors)
# --------------------------------------------------------------------------- #


def test_gate_rows_become_decisions_with_the_card_facts():
    (d,) = workboard.gate_decisions([{
        "key": "s1:r:ask:a1", "seq": 3, "session": "s1", "label": "coding-approval",
        "workflow": "improv-worker-v2", "opened_at": 100.0, "closed_at": None,
        "card": {"prompt": "x" * 400, "urgent": True, "held_by_parent": True,
                 "closes_at": 400.0, "options": [{"name": "yes"}, {"name": "no"}],
                 "recommended": "yes"}}])
    assert d["key"] == "gate:s1:r:ask:a1" and d["title"] == "coding-approval"
    assert d["urgent"] and d["for_parent"] and d["closes_at"] == 400.0
    assert d["options"] == ["yes", "no"] and len(d["detail"]) == workboard.DETAIL_CHARS
    assert workboard.gate_decisions([{"key": "k", "closed_at": 5.0, "card": {}}]) == []


def test_requests_only_pending_ones_count():
    out = workboard.request_decisions(
        spawn=[{"id": "s1", "status": "pending", "session": "p", "spec": {"role": "worker"},
                "reason": "child", "requested_at": "2026-12-07T04:24:11+00:00"},
               {"id": "s2", "status": "approved", "session": "p"}],
        kill=[{"id": "k1", "status": "pending", "session": "p", "target": "p-a"},
              {"id": "k2", "status": "reaped", "session": "p"}],
        adopt=[{"id": "a1", "status": "moving", "session": "p", "target": "q"},
               {"id": "a2", "status": "moot", "session": "p"}],
        restart={"id": "r1", "status": "pending", "session": "p", "reason": "x"})
    assert [d["key"] for d in out] == ["spawn:s1", "kill:k1", "adopt:a1", "restart:r1"]
    assert out[0]["title"] == "자식 세션 생성 (worker)"
    assert out[0]["opened_at"] == workboard.to_epoch("2026-12-07T04:24:11+00:00")
    assert out[3]["urgent"] is True
    assert workboard.request_decisions(restart={"status": "rejected"}) == []


def test_qa_and_thread_asks():
    qa = workboard.qa_decisions({"s1": {"waiting": [
        {"id": "qa-1", "title": "which?", "status": "stale",
         "updated_at": "2026-12-07T00:00:00+00:00"}]}, "s2": {"waiting": []}})
    assert [(d["key"], d["session"]) for d in qa] == [("qa:qa-1", "s1")]
    assert "낡음" in qa[0]["detail"]
    asks = workboard.ask_decisions([{"session": "s1", "thread": "th-1", "id": "m-1",
                                     "title": "t", "text": "go?", "choices": ["a", 3],
                                     "at": "2026-12-07T00:00:00+00:00"}])
    assert asks[0]["key"] == "ask:th-1:m-1" and asks[0]["options"] == ["a"]


def test_nudges_pending_become_decisions():
    out = workboard.nudge_decisions([
        {"id": "n1", "session": "s1", "status": "pending", "workflow": "wf",
         "message": "고르세요", "items": ["coding-approval", "loop_limit"], "opened": 10.0},
        {"id": "n2", "session": "s1", "status": "settled", "message": "x"}])
    assert [d["key"] for d in out] == ["nudge:n1"]
    assert out[0]["kind"] == "nudge" and "wel" not in out[0]["detail"]
    assert "coding-approval" in out[0]["detail"] and out[0]["opened_at"] == 10.0


def test_to_epoch_reads_numbers_and_iso():
    assert workboard.to_epoch(5) == 5.0
    assert workboard.to_epoch("1970-01-01T00:00:10Z") == 10.0
    assert workboard.to_epoch("1970-01-01T00:00:10") == 10.0
    assert workboard.to_epoch("nonsense") is None
    assert workboard.to_epoch(None) is None


# --------------------------------------------------------------------------- #
# stores
# --------------------------------------------------------------------------- #


def test_the_thread_store_lists_plain_asks_only(tmp_path):
    from claude_launcher.threads import store as threads_store

    st = threads_store.ThreadStore(tmp_path / "threads.sqlite3")
    tid = st.open("s1", "s1", "topic", "context")["thread"]["id"]
    st.post("s1", tid, "pick one", kind="ask",
            data={"type": "choice", "choices": ["a", "b"], "answer": None})
    st.post("s1", tid, "gate", kind="ask",
            data={"type": "approve", "choices": [], "answer": None,
                  "gate": {"kind": "ask", "cwd": "/x", "scope": "s1", "ask": "ask2-x"}})
    other = st.open("s2", "s2", "other", "")["thread"]["id"]
    st.post("s2", other, "not asked for", kind="ask",
            data={"type": "text", "choices": [], "answer": None})
    rows = st.open_plain_asks(["s1"])
    assert [(r["session"], r["text"], r["choices"]) for r in rows] == [("s1", "pick one", ["a", "b"])]
    assert st.open_plain_asks([]) == []


def test_work_threads_reads_owners_and_work_report_issue_refs(tmp_path):
    from claude_launcher.threads import store as threads_store

    st = threads_store.ThreadStore(tmp_path / "threads.sqlite3")
    t1 = st.open("s1", "s1", "mine", "context")["thread"]["id"]
    st.invite("s1", t1, "s3")
    st.post("s1", t1, "update", kind="message",
            data={"work_report": {"items": [
                {"title": "x", "state": "doing", "issue": "c-7", "sessions": ["s4"]}]}})
    t2 = st.open("s2", "s2", "other", "ctx")["thread"]["id"]
    st.post("s2", t2, "update", kind="message",
            data={"work_report": {"items": [{"title": "y", "state": "doing", "issue": "c-7"}]}})
    st.open("s2", "s2", "unrelated", "ctx")
    rows = st.work_threads(["s1"], ["c-7"])
    by_id = {r["id"]: r for r in rows}
    assert set(by_id) == {t1, t2}
    assert by_id[t2]["issues"] == ["c-7"]
    assert by_id[t1]["participants"] == ["s1", "s3", "s4"]
    assert by_id[t2]["participants"] == ["s2"]


def test_pin_store_roundtrip_updates_and_limits(tmp_path):
    path = tmp_path / "work_pins.json"
    store = PinStore(path)
    first = store.pin("s1", "c-1", "why", now=100.0)
    assert first["at"] == 100.0 and first["note"] == "why"
    again = store.pin("s1", "c-1", "because", now=200.0)
    assert again["at"] == 100.0 and again["note"] == "because"
    assert [p["issue"] for p in store.for_session("s1")] == ["c-1"]
    # a second store on the same file sees the same pins
    assert PinStore(path).list() == [again]
    assert store.unpin("s1", "c-1") is True
    assert store.unpin("s1", "c-1") is False
    for bad in ("", "bad issue", None):
        try:
            store.pin("s1", bad)
        except PinError:
            pass
        else:
            raise AssertionError(f"accepted issue {bad!r}")
    for i in range(50):
        store.pin("s1", f"c-{i}")
    try:
        store.pin("s1", "c-overflow")
    except PinError as exc:
        assert "at most 50" in str(exc)
    else:
        raise AssertionError("a session held more than 50 pins")


# --------------------------------------------------------------------------- #
# reading the daemon and routes
# --------------------------------------------------------------------------- #


def _stub_session(name, *, parent=None, status="idle", exited=False, held_at=None, **kw):
    return SimpleNamespace(
        sdef=SessionDef(name=name, harness="claude", cwd="/w", parent=parent,
                        task=kw.pop("task", None), issue=kw.pop("issue", None)),
        exited=exited, archived_at=None, held_at=held_at, delayed_at=None,
        failed_at=None, paused_at=None, created_at=None,
        status=lambda: status, last_activity_at=lambda: None)


def test_collect_reads_every_source_and_one_failing_does_not_stop_the_rest():
    async def run():
        sessions = [_stub_session("r", task="first\nsecond", issue="c-1"),
                    _stub_session("r-a", parent="r", status="busy")]

        class Gates:
            def rows(self, state, limit):
                assert state == "open"
                return [{"key": "g1", "session": "r-a", "label": "gate", "opened_at": 10.0,
                         "card": {}}]

        class Broken:
            def rail(self):
                raise RuntimeError("qa down")

        class Spawns:
            def list(self):
                return [{"id": "x", "status": "pending", "session": "r", "spec": {}}]

        class Threads:
            def open_plain_asks(self, owners):
                assert sorted(owners) == ["r", "r-a"]
                return []

            def work_threads(self, owners, issues):
                assert sorted(owners) == ["r", "r-a"] and "c-1" in issues
                return []

        class Plans:
            def rail(self):
                return {}

        class Board:
            async def work_boards(self, sessions):
                return {"available": True, "boards": [{
                    "board": "claunch", "root": "/w", "error": None,
                    "issues": [ISSUE("c-1", title="epic", issue_type="epic")],
                    "edges": []}]}

        class Pins:
            def list(self):
                return [{"session": "r", "issue": "c-1", "note": "why", "at": 10.0}]

        class Nudges:
            def list(self):
                return []

        class Mesh:
            def meshes_for_session(self, name):
                return []

        app = {"manager": SimpleNamespace(list=lambda: sessions), "gates": Gates(),
               "qa": Broken(), "spawn_gate": Spawns(), "threads": Threads(),
               "plans": Plans(), "beads": Board(), "work_pins": Pins(),
               "flow_nudge": Nudges(), "mesh": Mesh()}
        board = await workboard.collect(app, now=NOW)
        assert board["sources"]["gates"] == "ok"
        assert board["sources"]["qa"].startswith("error:")
        assert board["sources"]["beads"] == "ok"
        row = next(r for r in board["rows"] if r["id"] == "c-1")
        assert row["pinned"]
        assert {e["id"] for e in row["events"] if e["needs_user"]} == {"gate:g1", "spawn:x"}

    asyncio.run(run())


def test_the_route_answers_from_the_daemons_records(home):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        stamp = "2026-12-01T00:00:00+00:00"
        for name, parent in (("root", None), ("root-a", "root")):
            mgr._sessions[name] = DeadSession(
                SessionDef(name=name, harness="claude", cwd="/w", parent=parent),
                exit_code=0, exited_at=stamp, held_at=stamp)
        mgr._sessions["done"] = DeadSession(
            SessionDef(name="done", harness="claude", cwd="/w"), exit_code=0, exited_at=stamp)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/workboard", headers=BEARER)
            assert resp.status == 200
            body = await resp.json()
            assert [r["id"] for r in body["rows"]] == ["session:root"]
            row = body["rows"][0]
            assert row["kind"] == "session"
            assert {e["session"] for e in row["events"] if e["kind"] == "session"} == {
                "root", "root-a"}
            for key in ("gates", "requests", "qa", "asks", "beads", "plans",
                        "threads", "pins", "favorites", "nudges", "messages"):
                assert key in body["sources"], key
            resp = await client.get("/api/workboard?project=nothing", headers=BEARER)
            assert (await resp.json())["rows"] == []
            resp = await client.get("/api/workboard?session=root", headers=BEARER)
            body = await resp.json()
            assert body["session"] == "root" and body["rows"] == []
            # the routes of the two pages it replaced are gone
            for gone in ("/api/timeline/view", "/api/ctxsum/sessions", "/api/attention/events"):
                assert (await client.get(gone, headers=BEARER)).status == 404, gone
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_pin_routes_add_list_and_remove(tmp_path):
    async def run():
        app = web.Application()
        workboard.install(app, PinStore(tmp_path / "work_pins.json"))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/work/pins", json={"session": "s1", "issue": "c-1", "note": "why"})
            assert resp.status == 200
            assert (await resp.json())["pin"]["note"] == "why"
            resp = await client.post(
                "/api/work/pins", json={"session": "s1", "issue": "bad issue!"})
            assert resp.status == 400
            resp = await client.get("/api/work/pins?session=s1")
            assert [p["issue"] for p in (await resp.json())["pins"]] == ["c-1"]
            resp = await client.get("/api/work/pins?session=s2")
            assert (await resp.json())["pins"] == []
            resp = await client.delete("/api/work/pins/c-1?session=s1")
            assert (await resp.json())["removed"] is True
            resp = await client.delete("/api/work/pins/c-1?session=s1")
            assert (await resp.json())["removed"] is False
        finally:
            await client.close()

    asyncio.run(run())


def test_favorite_routes_add_list_and_remove(tmp_path):
    async def run():
        app = web.Application()
        workboard.install(app, PinStore(tmp_path / "work_pins.json"))
        app["work_favorites"] = FavoriteStore(tmp_path / "work_favorites.json")
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/work/favorites", json={"kind": "row", "row_id": "c-1"})
            assert resp.status == 200
            assert (await resp.json())["favorite"]["kind"] == "row"
            resp = await client.post(
                "/api/work/favorites",
                json={"kind": "event", "row_id": "c-1", "event_id": "gate:g1",
                      "title": "gate one"})
            assert resp.status == 200
            assert (await resp.json())["favorite"]["title"] == "gate one"
            resp = await client.post(
                "/api/work/favorites", json={"kind": "bogus", "row_id": "c-1"})
            assert resp.status == 400
            resp = await client.post(
                "/api/work/favorites", json={"kind": "event", "row_id": "c-1"})
            assert resp.status == 400
            resp = await client.get("/api/work/favorites")
            favorites = (await resp.json())["favorites"]
            assert [(f["kind"], f["row_id"], f["event_id"]) for f in favorites] == [
                ("row", "c-1", ""), ("event", "c-1", "gate:g1")]
            resp = await client.delete("/api/work/favorites?kind=row&row_id=c-1")
            assert (await resp.json())["removed"] is True
            resp = await client.delete(
                "/api/work/favorites",
                json={"kind": "event", "row_id": "c-1", "event_id": "gate:g1"})
            assert (await resp.json())["removed"] is True
            resp = await client.delete(
                "/api/work/favorites",
                json={"kind": "event", "row_id": "c-1", "event_id": "gate:g1"})
            assert (await resp.json())["removed"] is False
            resp = await client.get("/api/work/favorites")
            assert (await resp.json())["favorites"] == []
        finally:
            await client.close()

    asyncio.run(run())


def test_work_pane_wiring_reuses_the_workboard_renderer():
    from pathlib import Path

    static = Path(workboard.__file__).resolve().parents[1] / "web" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    app_js = (static / "app.js").read_text(encoding="utf-8")
    page = (static / "workboard-page.js").read_text(encoding="utf-8")
    pane = (static / "work-pane.js").read_text(encoding="utf-8")
    assert 'id="term-workbtn"' in html
    assert '<script src="static/work-pane.js"></script>' in html
    assert 'btn: "term-workbtn", title: "◈ work"' in app_js
    assert '"term-workbtn": "work"' in app_js
    assert 'if (kind === "work") { globalThis.WorkPane?.mount(body, name); return rec; }' in app_js
    assert 'if (kind === "work") globalThis.WorkPane?.unmount();' in app_js
    assert 'work: "WorkPane"' in app_js
    assert '$("term-workbtn").addEventListener("click", () => openHeaderPane("term-workbtn", currentName));' in app_js
    assert "function createBoard(opts = {})" in page
    assert "page.create = createBoard" in page
    assert "function groupSection(" in page
    assert "globalThis.WorkPane = WorkPaneModule();" in pane
    assert "WorkboardPage.create({ host: el, session, pane: true })" in pane
