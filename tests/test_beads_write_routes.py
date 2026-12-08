"""The board's four write routes (claunch-ol67h), over their routes.

``POST /api/beads/{id}/comments|status|labels|deps`` exist so another
service (gds6) writes the board over the daemon's HTTP surface instead of
forking ``claunch beads``. The point the tests pin is that they are NOT a
second write path: each route composes the argv ``claunch beads`` composes
and hands it to :meth:`daemon.beads.Board.br`, where the board call policy
is checked once and ``--actor`` is stamped. So these tests cover:

- each route's success, its 400 (bad body or refused transition), its 404
  (no board, unknown issue) and its 503 (board unreachable);
- the audit actor: a body ``actor`` wins, the request's declared actor is
  the default, and it reaches ``br``'s ``--actor``;
- equivalence with the CLI door on the same board: the same command is
  composed and the same board facts come out;
- a board-call-policy refusal is a 400 on the route, never a 500 or a 503;
- a close the board refuses (its assignee guard) is a 400 with the board's
  own words, not a retryable 503.

``br`` never runs: :class:`tests.test_beads_daemon.FakeBr` answers the argv
and keeps the board in memory.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from claude_launcher import cli_beads
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_beads_daemon import BEARER, FakeBr, _board, repo  # noqa: F401


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
async def _serve(tmp_path, board):
    from aiohttp.test_utils import TestClient, TestServer

    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(
        mgr, "sekrit", started_at=time.monotonic(), mesh=mm, beads=board)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def _board_at(br, root):
    """A board whose ``root_for`` always answers ``root`` (board or not)."""
    return beads_mod.Board(br, root_for=lambda cwd: root)


def _cross(tmp_path):
    """A directory with no board in it."""
    empty = tmp_path / "noboard"
    empty.mkdir(parents=True, exist_ok=True)
    return empty


def _run(coro_factory):
    asyncio.run(coro_factory())


def _writes(br, verb, sub=None):
    """Every ``br`` call that was this verb (and subcommand)."""
    return [
        call for call in br.calls
        if verb in call and (sub is None or sub in call)
    ]


def _actor_of(call):
    return call[call.index("--actor") + 1]


async def _apply_cli(br, root, args, actor):
    """The CLI door's half: the policy, then the argv ``plan`` composes.

    This is what ``claunch beads <args>`` does to a board -- the same
    :func:`cli_beads.check_call_policy` and :func:`cli_beads.plan` the
    daemon's :meth:`Board.br` uses -- with ``FakeBr`` answering instead of
    the binary. The HTTP path is compared against it on the same board.
    """
    cli_beads.check_call_policy(args)
    commands = cli_beads.plan(
        list(args) + ["--json"], Path(root), actor,
        db_exists=True, jsonl_exists=False)
    for cmd in commands:
        code, out, err = await br(cmd, str(root))
        assert code == 0, (cmd, code, out, err)


# The four routes: a valid body and a body each one must refuse.
CASES = {
    "comments": ({"text": "hello"}, {"text": "   "}),
    "status": ({"status": "in_progress"}, {"status": "not-a-status"}),
    "labels": ({"add": ["alpha"]}, {"add": 5}),
    "deps": ({"dep": "t-2"}, {"dep": ""}),
}


def _two_issues():
    br = FakeBr()
    br.add(id="t-1")
    br.add(id="t-2")
    return br


# --------------------------------------------------------------------------- #
# each route: success, 400, 404, 503
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("route", list(CASES))
def test_each_route_answers_its_success(route, tmp_path, repo):
    good, _ = CASES[route]
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                f"/api/beads/t-1/{route}",
                json={**good, "cwd": str(repo)}, headers=BEARER)
            doc = await resp.json()
            assert resp.status in (200, 201), doc
            assert doc["issue"] == "t-1"
        finally:
            await client.close()

    _run(run)


@pytest.mark.parametrize("route", list(CASES))
def test_each_route_refuses_a_bad_body_with_400(route, tmp_path, repo):
    _, bad = CASES[route]
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                f"/api/beads/t-1/{route}",
                json={**bad, "cwd": str(repo)}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 400, doc
            assert doc["error"]
        finally:
            await client.close()

    _run(run)


@pytest.mark.parametrize("route", list(CASES))
def test_each_route_answers_no_board_with_404(route, tmp_path, repo):
    good, _ = CASES[route]
    br = _two_issues()
    # The route resolves a root that has no .beads/beads.db under it.
    empty = _cross(tmp_path)

    async def run():
        client = await _serve(tmp_path, _board_at(br, empty))
        try:
            resp = await client.post(
                f"/api/beads/t-1/{route}",
                json={**good, "cwd": str(empty)}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 404, doc
            assert "no board" in doc["error"]
        finally:
            await client.close()

    _run(run)


@pytest.mark.parametrize("route", list(CASES))
def test_each_route_answers_an_unknown_issue_with_404(route, tmp_path, repo):
    good, _ = CASES[route]
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                f"/api/beads/t-404/{route}",
                json={**good, "cwd": str(repo)}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 404, doc
            assert "t-404" in doc["error"]
        finally:
            await client.close()

    _run(run)


@pytest.mark.parametrize("route", list(CASES))
def test_each_route_answers_an_unreachable_board_with_503(route, tmp_path, repo):
    good, _ = CASES[route]
    br = _two_issues()
    board = _board(br, repo)
    board._backend.available = lambda: False

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.post(
                f"/api/beads/t-1/{route}",
                json={**good, "cwd": str(repo)}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 503, doc
        finally:
            await client.close()

    _run(run)


# --------------------------------------------------------------------------- #
# actor
# --------------------------------------------------------------------------- #
def test_a_body_actor_reaches_the_board_audit_column(tmp_path, repo):
    """gds6's ``--actor gds6`` becomes the comment's author, as before."""
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/comments",
                json={"cwd": str(repo), "text": "hello", "actor": "gds6"},
                headers=BEARER)
            assert resp.status == 201, await resp.json()
        finally:
            await client.close()

    _run(run)
    writes = _writes(br, "comments", "add")
    assert len(writes) == 1, writes
    assert _actor_of(writes[0]) == "gds6"
    assert br.comments["t-1"] == [{"author": "gds6", "text": "hello"}]


def test_the_declared_actor_is_the_default(tmp_path, repo):
    """No body actor: the request's own declaration is stamped."""
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/comments",
                json={"cwd": str(repo), "text": "hello"},
                headers={**BEARER, "X-Claunch-Actor": "agent:s1"})
            assert resp.status == 201, await resp.json()
        finally:
            await client.close()

    _run(run)
    assert _actor_of(_writes(br, "comments", "add")[0]) == "agent:s1"


def test_the_body_actor_beats_the_declared_one(tmp_path, repo):
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/comments",
                json={"cwd": str(repo), "text": "hello", "actor": "gds6"},
                headers={**BEARER, "X-Claunch-Actor": "agent:s1"})
            assert resp.status == 201, await resp.json()
        finally:
            await client.close()

    _run(run)
    assert _actor_of(_writes(br, "comments", "add")[0]) == "gds6"


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #
def test_a_status_change_moves_the_issue(tmp_path, repo):
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/status",
                json={"cwd": str(repo), "status": "in_progress", "actor": "gds6"},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["status"] == "in_progress"
        finally:
            await client.close()

    _run(run)
    assert br.issues["t-1"]["status"] == "in_progress"


def test_closing_is_the_close_command_with_its_reason(tmp_path, repo):
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/status",
                json={"cwd": str(repo), "status": "closed",
                      "reason": "done", "actor": "gds6"},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["status"] == "closed"
        finally:
            await client.close()

    _run(run)
    closes = _writes(br, "close")
    assert len(closes) == 1, closes
    assert closes[0][closes[0].index("--reason") + 1] == "done"
    assert br.issues["t-1"]["status"] == "closed"
    assert br.issues["t-1"]["close_reason"] == "done"


class _AssigneeGuardBr(FakeBr):
    """``bd``'s close guard: an issue assigned to somebody else is not closed
    by a bare ``close`` -- it asks for ``--force`` (or a reclaim) first."""

    async def __call__(self, argv, cwd):
        args = list(argv)
        actor = None
        i = 1
        while i + 1 < len(args) and args[i] in ("--db", "--actor"):
            if args[i] == "--actor":
                actor = args[i + 1]
            i += 2
        if i < len(args) and args[i] == "close":
            iid = args[i + 1] if i + 1 < len(args) else ""
            issue = self.issues.get(iid) or {}
            if (issue.get("assignee")
                    and issue["assignee"] != actor
                    and "--force" not in args):
                return 1, "", (
                    f"issue {iid} is assigned to {issue['assignee']}; "
                    f"pass --force or reclaim it first")
        return await super().__call__(argv, cwd)


def test_a_close_the_board_refuses_is_a_400_with_its_words(tmp_path, repo):
    """The assignee guard is the caller's mistake, not an outage."""
    br = _AssigneeGuardBr()
    br.add(id="t-1", assignee="s9")

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/status",
                json={"cwd": str(repo), "status": "closed", "actor": "gds6"},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 400, doc
            assert "assigned to s9" in doc["error"]
            assert br.issues["t-1"]["status"] != "closed"
        finally:
            await client.close()

    _run(run)


def test_force_passes_the_close_guard(tmp_path, repo):
    br = _AssigneeGuardBr()
    br.add(id="t-1", assignee="s9")

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/status",
                json={"cwd": str(repo), "status": "closed", "force": True,
                      "actor": "gds6"},
                headers=BEARER)
            assert resp.status == 200, await resp.json()
        finally:
            await client.close()

    _run(run)
    assert br.issues["t-1"]["status"] == "closed"


# --------------------------------------------------------------------------- #
# labels and deps
# --------------------------------------------------------------------------- #
def test_labels_are_added_and_removed(tmp_path, repo):
    br = FakeBr()
    br.add(id="t-1", labels=["beta", "keep"])

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/labels",
                json={"cwd": str(repo), "add": ["alpha"],
                      "remove": ["beta"], "actor": "gds6"},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["added"] == ["alpha"] and doc["removed"] == ["beta"]
        finally:
            await client.close()

    _run(run)
    assert br.issues["t-1"]["labels"] == ["keep", "alpha"]


def test_a_label_list_is_one_flag_with_comma_values(tmp_path, repo):
    """Two or more labels are ONE flag holding commas, not a repeated flag.

    The remote board's parser refuses a flag given twice ("``--add-label``
    is given twice") while it splits a comma value into the same list, and
    ``bd update`` reads the comma form identically -- so this argv is the
    one both doors carry (claunch-ol67h peer review).
    """
    br = FakeBr()
    br.add(id="t-1", labels=["beta", "keep"])

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/labels",
                json={"cwd": str(repo), "add": ["alpha", "gamma"],
                      "remove": ["beta", "keep"], "actor": "gds6"},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["added"] == ["alpha", "gamma"]
            assert doc["removed"] == ["beta", "keep"]
        finally:
            await client.close()

    _run(run)
    writes = _writes(br, "update")
    assert len(writes) == 1, writes
    assert writes[0].count("--add-label") == 1, writes[0]
    assert writes[0].count("--remove-label") == 1, writes[0]
    assert writes[0][writes[0].index("--add-label") + 1] == "alpha,gamma"
    assert writes[0][writes[0].index("--remove-label") + 1] == "beta,keep"
    assert br.issues["t-1"]["labels"] == ["alpha", "gamma"]


def test_a_dependency_edge_is_added(tmp_path, repo):
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/deps",
                json={"cwd": str(repo), "dep": "blocks:t-2", "actor": "gds6"},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["dep"] == "t-2" and doc["type"] == "blocks"
        finally:
            await client.close()

    _run(run)
    assert br.deps["t-1"] == [
        {"issue_id": "t-1", "depends_on_id": "t-2", "type": "blocks"}]


# --------------------------------------------------------------------------- #
# the policy is still the one gate
# --------------------------------------------------------------------------- #
def test_a_policy_refusal_is_a_400_on_the_route(tmp_path, repo, monkeypatch):
    """A route cannot bypass ``Board.br``: whatever the policy refuses there
    is refused here too, and as a 400 (the caller's mistake), not a 500 or a
    503. The write never reaches the board."""
    br = _two_issues()
    monkeypatch.setattr(
        beads_mod, "call_policy_reason",
        lambda args, transport="local", door="daemon": "issues.sweep has no call site in this repository")

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            resp = await client.post(
                "/api/beads/t-1/status",
                json={"cwd": str(repo), "status": "in_progress"},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 400, doc
            assert "refused by the board call policy" in doc["error"]
        finally:
            await client.close()

    _run(run)
    assert not _writes(br, "update"), br.calls


# --------------------------------------------------------------------------- #
# equivalence with the CLI door, on the same board
# --------------------------------------------------------------------------- #
def test_a_comment_matches_the_cli(tmp_path, repo):
    """The same comment on the same issue, through both doors."""
    br = FakeBr()
    br.add(id="t-1")

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            await _apply_cli(
                br, repo, ["comments", "add", "t-1", "same text"], "gds6")
            resp = await client.post(
                "/api/beads/t-1/comments",
                json={"cwd": str(repo), "text": "same text", "actor": "gds6"},
                headers=BEARER)
            assert resp.status == 201, await resp.json()
        finally:
            await client.close()

    _run(run)
    writes = _writes(br, "comments", "add")
    assert len(writes) == 2, writes
    assert writes[0] == writes[1], writes
    assert br.comments["t-1"] == [
        {"author": "gds6", "text": "same text"},
        {"author": "gds6", "text": "same text"},
    ]


def test_a_status_change_matches_the_cli(tmp_path, repo):
    br = FakeBr()
    br.add(id="t-1")

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            await _apply_cli(
                br, repo, ["update", "t-1", "--status", "in_progress"], "gds6")
            resp = await client.post(
                "/api/beads/t-1/status",
                json={"cwd": str(repo), "status": "in_progress", "actor": "gds6"},
                headers=BEARER)
            assert resp.status == 200, await resp.json()
        finally:
            await client.close()

    _run(run)
    writes = _writes(br, "update")
    assert len(writes) == 2, writes
    assert writes[0] == writes[1], writes
    assert br.issues["t-1"]["status"] == "in_progress"


def test_a_label_change_matches_the_cli(tmp_path, repo):
    br = FakeBr()
    br.add(id="t-1", labels=["beta", "keep"])

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            await _apply_cli(
                br, repo,
                ["update", "t-1", "--add-label", "alpha",
                 "--remove-label", "beta"], "gds6")
            resp = await client.post(
                "/api/beads/t-1/labels",
                json={"cwd": str(repo), "add": ["alpha"],
                      "remove": ["beta"], "actor": "gds6"},
                headers=BEARER)
            assert resp.status == 200, await resp.json()
        finally:
            await client.close()

    _run(run)
    writes = _writes(br, "update")
    assert len(writes) == 2, writes
    assert writes[0] == writes[1], writes
    assert br.issues["t-1"]["labels"] == ["keep", "alpha"]


def test_a_dependency_edge_matches_the_cli(tmp_path, repo):
    br = _two_issues()

    async def run():
        client = await _serve(tmp_path, _board(br, repo))
        try:
            await _apply_cli(
                br, repo,
                ["dep", "add", "t-1", "t-2", "--type", "blocks"], "gds6")
            resp = await client.post(
                "/api/beads/t-1/deps",
                json={"cwd": str(repo), "dep": "t-2",
                      "type": "blocks", "actor": "gds6"},
                headers=BEARER)
            assert resp.status == 200, await resp.json()
        finally:
            await client.close()

    _run(run)
    writes = _writes(br, "dep", "add")
    assert len(writes) == 2, writes
    assert writes[0] == writes[1], writes
    # The edge is a set fact: the same pair added twice reads as one edge.
    edges = {(e["depends_on_id"], e["type"]) for e in br.deps.get("t-1", [])}
    assert edges == {("t-2", "blocks")}
