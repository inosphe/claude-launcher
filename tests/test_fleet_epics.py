"""The Fleet page's epic manager (claunch-ej2vw): ``GET /api/fleet/epics``
lists a workspace board's open milestone epics with their planner values,
``POST /api/fleet/epics/<spec>/planner`` changes them the way
``claunch milestone planner --set`` does (``milestone.set_planner``, the
PLANNER CHANGED comment included) and ``POST /api/fleet/epics/<spec>/close``
closes the epic -- refused while a scheduler over it is alive."""
from __future__ import annotations

import asyncio

import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import fleet_preflight, milestone, workspaces
from claude_launcher.daemon import fleet_api
from test_workspec_import import FakeBackend


def _body(planner: dict) -> str:
    return ("## 목표\nm\n\n## 계획 도구 연결\n```yaml\n"
            + yaml.safe_dump(planner, allow_unicode=True) + "```\n")


PLANNER = {"format": 1, "kind": "gds6", "server": "http://planner.test", "workspace": "w",
           "project": "p", "milestone": "M1", "repo": "/r", "base_branch": "main",
           "integration_branch": "m1", "command": "gds6-worker design",
           "candidate_test": "make test", "excluded_globs": ["docs/**", "*.md"]}


class Board:
    """The calls epic_rows, set_planner and the close route make, over a
    dict of issues; writes are kept to be read back."""

    def __init__(self, issues=()):
        self.issues = {i["id"]: dict(i) for i in issues}
        self.comments, self.closed = [], []

    def run(self, args):
        assert args[:3] == ["list", "--type", "epic"], args
        return [i for i in self.issues.values() if i.get("issue_type") == "epic"]

    def list_label(self, label):
        return [i for i in self.issues.values() if label in i.get("labels", [])]

    def show(self, iid):
        if iid not in self.issues:
            raise milestone.MilestoneError(f"{iid}: not on the board")
        return self.issues[iid]

    def update(self, iid, *args):
        assert args[0] == "--description", args
        self.issues[iid]["description"] = args[1]

    def comment(self, iid, text):
        self.comments.append((iid, text))

    def close(self, iid, reason):
        self.closed.append((iid, reason))
        self.issues[iid]["status"] = "closed"


def _epic(name, iid, planner=PLANNER, status="open", kids=()):
    return {"id": iid, "issue_type": "epic", "status": status, "title": f"{name} title",
            "labels": [f"spec:{name}"], "external_ref": f"spec:{name}:milestone",
            "description": _body(planner) if planner is not None else "## 목표\nm\n",
            "dependents": [{"id": k, "status": s, "dependency_type": "parent-child"}
                           for k, s in kids]}


def _board():
    return Board([
        _epic("sz-M2", "e2", kids=[("s1", "open"), ("s2", "closed"), ("s3", "in_progress")]),
        _epic("sz-M1", "e1"),
        _epic("old", "e0", status="closed"),
        _epic("bare", "e3", planner=None),
        {"id": "x1", "issue_type": "epic", "status": "open", "title": "not a milestone",
         "labels": [], "external_ref": ""},
    ])


def _run(scenario, board):
    async def go():
        app = web.Application()
        fleet_api.install(app, backend=lambda *a, **k: FakeBackend(), board=lambda _d: board,
                          queue_timer=False)
        async with TestClient(TestServer(app)) as client:
            async def call(method, path, body=None, status=200):
                r = await client.request(method, "/api/fleet/" + path, json=body)
                assert r.status == status, await r.text()
                return await r.json()
            await scenario(call)
    asyncio.run(go())


def _workspace(tmp_path, name="ws"):
    d = tmp_path / name
    d.mkdir()
    return workspaces.add(str(d), name=name).path


# ------------------------------------------------------------ the rows


def test_the_rows_are_the_open_milestone_epics_with_their_planner_values():
    rows = fleet_preflight.epic_rows(_board())
    assert [r["spec"] for r in rows] == ["bare", "sz-M1", "sz-M2"]
    m2 = rows[2]
    assert (m2["issue"], m2["title"], m2["status"]) == ("e2", "sz-M2 title", "open")
    assert list(m2["planner"]) == list(milestone.PLANNER_EDITABLE)
    assert m2["planner"]["candidate_test"] == "make test"
    assert m2["planner"]["landing"] == "", "a value the epic does not record is empty"
    assert m2["planner"]["excluded_globs"] == "[docs/**, '*.md']", "a list is shown as flow YAML"
    assert (m2["children"], m2["open_children"]) == (3, 2)
    assert m2["planner_error"] == ""
    assert "no readable planner block" in rows[0]["planner_error"]


# ------------------------------------------------------------ the routes


def test_the_list_route_reads_the_chosen_workspace_board(home, tmp_path):
    _workspace(tmp_path)

    async def scenario(call):
        out = await call("GET", "epics?workspace=ws")
        assert [r["spec"] for r in out["epics"]] == ["bare", "sz-M1", "sz-M2"]
        assert out["editable"] == list(milestone.PLANNER_EDITABLE)
        assert out["board_dir"]
        refused = await call("GET", "epics", status=400)
        assert refused["workspace_error"]
    _run(scenario, _board())


def test_a_planner_change_rewrites_the_epic_and_leaves_the_comment(home, tmp_path):
    _workspace(tmp_path)
    board = _board()

    async def scenario(call):
        out = await call("POST", "epics/sz-M1/planner",
                         {"workspace": "ws", "set": {"candidate_test": "make quick", "server": "http://planner.test"}})
        assert out["epic"] == "e1"
        assert out["changed"] == [{"key": "candidate_test", "old": "make test", "new": "make quick"}]
        rec = milestone.planner_of(board, "e1")
        assert rec["candidate_test"] == "make quick" and rec["kind"] == "gds6"
        (iid, text), = board.comments
        assert iid == "e1" and text.startswith(f"{milestone.PLANNER_CHANGED} by user")
        assert "'make test' -> 'make quick'" in text
        # The same value again: nothing written.
        again = await call("POST", "epics/sz-M1/planner",
                           {"workspace": "ws", "set": {"candidate_test": "make quick"}})
        assert again["changed"] == [] and len(board.comments) == 1
        # set_planner's own refusals come back as 400 with its reason.
        bad = await call("POST", "epics/sz-M1/planner",
                         {"workspace": "ws", "set": {"kind": "other"}}, status=400)
        assert "cannot be changed here" in bad["error"]
        empty = await call("POST", "epics/sz-M1/planner",
                           {"workspace": "ws", "set": {"candidate_test": " "}}, status=400)
        assert "empty value" in empty["error"]
        await call("POST", "epics/sz-M1/planner", {"workspace": "ws", "set": {}}, status=400)
        await call("POST", "epics/nope/planner",
                   {"workspace": "ws", "set": {"candidate_test": "x"}}, status=400)
    _run(scenario, board)


def test_closing_an_epic_closes_it_on_the_board(home, tmp_path):
    _workspace(tmp_path)
    board = _board()

    async def scenario(call):
        out = await call("POST", "epics/sz-M2/close", {"workspace": "ws", "reason": "abandoned"})
        assert out == {"ok": True, "epic": "e2"}
        (iid, reason), = board.closed
        assert iid == "e2" and reason.startswith("closed on the Fleet page by user")
        assert reason.endswith(": abandoned")
        listed = await call("GET", "epics?workspace=ws")
        assert "sz-M2" not in [r["spec"] for r in listed["epics"]], "a closed epic leaves the list"
        again = await call("POST", "epics/sz-M2/close", {"workspace": "ws"}, status=400)
        assert "already closed" in again["error"]
    _run(scenario, board)


def test_an_epic_under_a_live_scheduler_is_not_closed(home, tmp_path, monkeypatch):
    _workspace(tmp_path)
    board = _board()
    # A recorded milestone launch over sz-M2 whose root session is alive.
    monkeypatch.setattr(fleet_api.fleet_launches, "list_records", lambda limit=50: [
        {"id": "fl-1", "preset": "milestone", "ok": True, "mesh": "m", "sessions": ["sched-1"],
         "inputs": {"epic": "sz-M2"}}])
    monkeypatch.setattr(fleet_api.fleet_status, "_default_lookup",
                        lambda _app: lambda name: {"status": "running"} if name == "sched-1" else None)

    async def scenario(call):
        out = await call("POST", "epics/sz-M2/close", {"workspace": "ws"}, status=409)
        assert out["running"]["root"] == "sched-1"
        assert board.closed == []
    _run(scenario, board)
