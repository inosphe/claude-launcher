"""A failed run start is told to the person and holds kill-on-end (claunch-jlr6m).

s7098 (2026-11-18): its run reached done, its ``flow_start`` of the next run
was refused by a definition that did not compile, and three minutes later
kill-on-end ended it -- nothing but the agent's own terminal and daemon.log
said why. Three halves are tested here: the record ``flow_start`` leaves in
the slot (:mod:`claude_launcher.cflow2.start_failure`), the dashboard card
the daemon keeps for it (:meth:`flow_nudge.NudgeBoard.start_failure`), and the
MCP tool writing both. The kill-on-end hold is in ``test_run_event_clock``.
"""

from __future__ import annotations

import json
import textwrap

import pytest

from claude_launcher import daemon_client, mcp_server
from claude_launcher.cflow2 import frontend, runtime as v2, start_failure, store
from claude_launcher.daemon import flow_nudge

ONE = """\
cflow: 2
name: one
nodes:
  a: {prompt: A}
body: a
"""


def _finish(cwd: str, scope: str) -> str:
    st = v2.start(frontend.compile_text(ONE), cwd=cwd, scope=scope, caps={}, driver=scope)
    st = v2.report(st["tasks"][0]["instance"], cwd=cwd, scope=scope)
    assert st["status"] == "done"
    return st["run"]


# --------------------------------------------------------------------------- #
# the slot record
# --------------------------------------------------------------------------- #
def test_a_failed_start_after_a_done_run_is_recorded_against_that_run(home, tmp_path):
    cwd = str(tmp_path)
    done = _finish(cwd, "w1")
    rec = start_failure.record(cwd, "w1", workflow="improv-worker-v2",
                               error=ValueError("x.yaml:255: unknown precheck 'fork'"),
                               session="w1", live_statuses=v2.LIVE_STATUSES)
    assert rec["after_run"] == done and rec["workflow"] == "improv-worker-v2"
    assert "unknown precheck 'fork'" in rec["error"]
    got = start_failure.current(cwd, "w1", done)
    assert got is not None and got["error"] == rec["error"]
    assert start_failure.current(cwd, "w1", "some-other-run") is None


def test_a_start_that_worked_afterwards_retires_the_record(home, tmp_path):
    cwd = str(tmp_path)
    done = _finish(cwd, "w1")
    start_failure.record(cwd, "w1", workflow="w", error="boom",
                         live_statuses=v2.LIVE_STATUSES)
    new = v2.start(frontend.compile_text(ONE), cwd=cwd, scope="w1", caps={},
                   driver="w1")["run"]
    assert new != done
    assert start_failure.current(cwd, "w1") is None
    assert start_failure.current(cwd, "w1", done) is None


def test_a_failure_beside_a_live_run_is_not_recorded(home, tmp_path):
    # The session still has its run: nothing is about to end it.
    cwd = str(tmp_path)
    v2.start(frontend.compile_text(ONE), cwd=cwd, scope="w1", caps={}, driver="w1")
    assert start_failure.record(cwd, "w1", workflow="w", error="refused",
                                live_statuses=v2.LIVE_STATUSES) is None
    assert start_failure.current(cwd, "w1") is None


def test_a_failure_in_an_empty_slot_is_recorded(home, tmp_path):
    cwd = str(tmp_path)
    rec = start_failure.record(cwd, "w1", workflow="w", error="does not compile",
                               live_statuses=v2.LIVE_STATUSES)
    assert rec["after_run"] is None
    assert start_failure.current(cwd, "w1") is not None


# --------------------------------------------------------------------------- #
# the dashboard card
# --------------------------------------------------------------------------- #
class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _board(where, alive=None):
    return flow_nudge.NudgeBoard(
        read_owed=lambda cwd, scope: None,
        read_position=lambda cwd, scope: where.get((cwd, scope)),
        clock=Clock(), alive=alive)


def test_the_card_is_an_error_named_for_the_failed_start():
    where = {("/p", "s1"): ("v2", "r1", "done", (), (), ())}
    board = _board(where)
    got = board.start_failure(session="s1", cwd="/p", scope="s1",
                              workflow="improv-worker-v2", error="x.yaml:255: unknown precheck")
    rec = got["request"]
    assert got["raised"] is True
    assert rec["kind"] == flow_nudge.START_FAILURE and rec["level"] == "error"
    assert rec["items"] == [flow_nudge.START_FAILURE_ITEM]
    assert rec["workflow"] == "improv-worker-v2" and "unknown precheck" in rec["message"]
    assert [r["status"] for r in board.list()] == ["pending"]


def test_a_second_failure_updates_the_one_card():
    where = {("/p", "s1"): ("v2", "r1", "done", (), (), ())}
    board = _board(where)
    first = board.start_failure(session="s1", cwd="/p", scope="s1", workflow="w", error="a")
    again = board.start_failure(session="s1", cwd="/p", scope="s1", workflow="w", error="b")
    assert again["raised"] is False and again["request"]["id"] == first["request"]["id"]
    rows = board.list()
    assert len(rows) == 1 and rows[0]["message"] == "b"


def test_the_card_settles_when_a_start_worked():
    where = {("/p", "s1"): ("v2", "r1", "done", (), (), ())}
    board = _board(where)
    board.start_failure(session="s1", cwd="/p", scope="s1", workflow="w", error="a")
    assert board.list()[0]["status"] == "pending"            # control
    where[("/p", "s1")] = ("v2", "r2", "running", ("a@1",), (), ())
    assert board.list()[0]["status"] == flow_nudge.SETTLED


def test_the_card_settles_when_the_session_ends_and_by_a_person():
    where = {("/p", "s1"): ("v2", "r1", "done", (), (), ())}
    alive = {"s1": True}
    board = _board(where, alive=lambda name: alive.get(name, False))
    rid = board.start_failure(session="s1", cwd="/p", scope="s1", workflow="w",
                              error="a")["request"]["id"]
    assert board.resolve(rid)["status"] == flow_nudge.SETTLED
    rid = board.start_failure(session="s1", cwd="/p", scope="s1", workflow="w",
                              error="a")["request"]["id"]
    alive["s1"] = False
    assert {r["id"]: r["status"] for r in board.list()}[rid] == flow_nudge.ENDED


def test_a_start_failure_card_is_kept_apart_from_a_flow_nudge():
    where = {("/p", "s1"): ("v2", "r1", "done", (), (), ())}
    board = _board(where)
    board.start_failure(session="s1", cwd="/p", scope="s1", workflow="w", error="a")
    got = board.emergency(session="s1", cwd="/p", scope="s1", message="help")
    assert got["raised"] is True
    assert sorted(r["kind"] for r in board.list()) == ["emergency", "start-failure"]


# --------------------------------------------------------------------------- #
# the MCP tool
# --------------------------------------------------------------------------- #
BROKEN = textwrap.dedent("""
    cflow: 2
    name: broken2
    inputs:
      issue: {type: string, precheck: nosuchcheck}
    nodes:
      a: {prompt: A}
    body: a
""")


class _Posts:
    def __init__(self) -> None:
        self.posts: list = []

    def post(self, path, body):
        self.posts.append((path, body))
        if path == "/api/cflow2/slot":
            # The clock took the directory: what a start needs to hear to
            # call itself as good as it looks (claunch-miiov).
            return {"remembered": True, "why": ""}
        return {"raised": True}


@pytest.fixture
def project(home, tmp_path, monkeypatch):
    d = tmp_path / "proj"
    (d / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    (d / ".claunch" / "workflows" / "v2" / "broken2.yaml").write_text(BROKEN, encoding="utf-8")
    (d / ".claunch" / "workflows" / "v2" / "one.yaml").write_text(ONE, encoding="utf-8")
    monkeypatch.chdir(d)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    client = _Posts()
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: client)
    return d, client


def _call(name, args):
    resp = mcp_server.SERVER.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    result = resp["result"]
    text = result["content"][0]["text"]
    return (None, text) if result["isError"] else (json.loads(text), None)


def test_flow_start_that_does_not_compile_records_and_raises_the_card(project):
    d, client = project
    _, err = _call("flow_start", {"workflow": "broken2"})
    assert err and "nosuchcheck" in err                      # the agent still sees it
    scope = store.normalize_scope(None)
    rec = start_failure.current(str(d), scope)
    assert rec is not None and rec["workflow"] == "broken2"
    assert "nosuchcheck" in rec["error"] and rec["session"] == "w1"
    [(path, body)] = client.posts
    assert path == "/api/flow-nudges"
    assert body["start_failure"] is True and body["session"] == "w1"
    assert body["scope"] == scope and body["workflow"] == "broken2"
    assert "nosuchcheck" in body["message"]


def test_flow_start_that_works_files_nothing(project):
    d, client = project
    st, err = _call("flow_start", {"workflow": "one"})
    assert err is None and st["status"] == "running"
    # A working start files no failure card. It does tell the daemon where
    # the slot lives, and only that: the clock scans the directories its
    # sessions stand in, and a start from another checkout is outside that
    # set (claunch-gwxi6). One post, the slot announcement.
    [(path, body)] = client.posts
    assert path == "/api/cflow2/slot"
    assert body["scope"] == store.normalize_scope(None)
    assert start_failure.current(str(d), store.normalize_scope(None)) is None
