"""Deleting a work spec's issues from its board (claunch-0h6d4).

``spec_delete`` picks the issues whose external_ref starts with
``spec:<name>:``, previews what deleting them does, refuses on in_progress
issues, live assignees and outside dependents (the last unless confirmed),
writes a record, and deletes with an explicit id list -- never --cascade.
The Fleet epic manager's routes (``/api/fleet/epics/<spec>/delete-preview``
and ``/delete``) add the typed confirmation and the Fleet cleanup; the board
call policy admits ``delete`` only in the shapes spec_delete writes.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import cli_beads, spec_delete, workspaces
from claude_launcher.daemon import actors, fleet_api, fleet_proposals, milestone_queue, paths
from test_workspec_import import FakeBackend


def _dep(src, dst, kind="parent-child"):
    return {"issue_id": src, "depends_on_id": dst, "type": kind}


class Board:
    """``claunch beads <args> --json`` over a dict of issues. Records every
    call so a test can read their order."""

    def __init__(self, rows):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.calls = []

    def run(self, args):
        self.calls.append(list(args))
        if args[:4] == ["list", "--all", "--limit", "0"]:
            return [dict(r) for r in self.rows.values()]
        if args[:3] == ["list", "--type", "epic"]:
            return [dict(r) for r in self.rows.values()
                    if r.get("issue_type") == "epic" and r.get("status") != "closed"]
        if args[0] == "show":
            ids = [a for a in args[1:] if not a.startswith("-")]
            return [{**self.rows[i], "comments": [{"text": f"c-{i}"}]} for i in ids if i in self.rows]
        if args[0] == "delete":
            ids = [a for a in args[1:] if not a.startswith("-")]
            assert cli_beads.call_policy_reason(args, door="daemon") is None, args
            if "--dry-run" in args:
                return {"would_delete": len(ids), "would_remove_dependencies": 2}
            for i in ids:
                self.rows.pop(i, None)
            return {"deleted": ids, "deleted_count": len(ids)}
        raise AssertionError(args)

    def show(self, iid):
        return self.rows[iid]


def _spec_rows(name="sz-m1", epic="e1", kids=(("e1.1", "open"), ("e1.2", "closed"))):
    rows = [{"id": epic, "issue_type": "epic", "status": "open", "title": "M1",
             "external_ref": f"spec:{name}:milestone", "labels": [f"spec:{name}"],
             "description": "## 목표\nm\n"}]
    for iid, st in kids:
        rows.append({"id": iid, "issue_type": "task", "status": st, "title": iid,
                     "external_ref": f"spec:{name}:{iid}", "dependencies": [_dep(iid, epic)]})
    return rows


def _board(extra=()):
    rows = _spec_rows()
    rows[1]["dependencies"].append(_dep("e1.1", "e1.2", "blocks"))
    rows += [
        # another spec whose name shares a prefix: not in the set
        {"id": "o1", "status": "open", "title": "other", "external_ref": "spec:sz-m10:x"},
        {"id": "o2", "status": "open", "title": "plain"},
    ]
    return Board(rows + list(extra))


# ------------------------------------------------------------ the preview


def test_the_preview_counts_the_set_its_edges_and_nothing_outside_the_prefix():
    board = _board()
    p = spec_delete.preview(board, "sz-m1")
    assert sorted(p["ids"]) == ["e1", "e1.1", "e1.2"]
    assert p["epic"] == "e1"
    assert p["by_status"] == {"open": 2, "in_progress": 0, "closed": 1}
    assert p["dependencies"] == 3  # two parent-child, one blocks
    assert p["outside"] == [] and p["refusals"] == [] and p["ok"] is True
    assert p["dry_run"] == {"would_delete": 3, "would_remove_dependencies": 2}
    dry = [c for c in board.calls if c[0] == "delete"]
    assert len(dry) == 1 and "--dry-run" in dry[0] and "--force" not in dry[0]


def test_an_outside_dependent_is_listed_and_refused_until_confirmed():
    board = _board([{"id": "o3", "status": "open", "title": "waits",
                     "dependencies": [_dep("o3", "e1.2", "blocks")]}])
    p = spec_delete.preview(board, "sz-m1")
    assert p["outside"] == [{"id": "o3", "title": "waits", "status": "open",
                             "assignee": "", "on": ["e1.2"]}]
    assert [r["code"] for r in p["refusals"]] == ["outside_dependents"]
    assert p["ok"] is False
    assert p["dry_run"] is None, "bd fails the dry run on an outside dependent"
    assert spec_delete.preview(board, "sz-m1", allow_outside=True)["ok"] is True


def test_in_progress_and_a_live_assignee_refuse():
    board = _board()
    board.rows["e1.1"].update(status="in_progress")
    board.rows["e1"].update(assignee="s9")
    p = spec_delete.preview(board, "sz-m1", alive=lambda s: s == "s9")
    codes = {r["code"]: r for r in p["refusals"]}
    assert codes["in_progress"]["ids"] == ["e1.1"]
    assert codes["live_assignee"]["ids"] == ["e1"]
    assert p["ok"] is False
    assert spec_delete.preview(board, "sz-m1", alive=lambda s: False)["refusals"] == [
        codes["in_progress"]]


# ------------------------------------------------------------ the deletion


def test_a_wrong_confirmation_deletes_nothing(tmp_path):
    board = _board()
    with pytest.raises(spec_delete.SpecDeleteError, match="확인 문구"):
        spec_delete.execute(board, "sz-m1", confirm="sz-m", record=tmp_path / "r.json")
    assert board.calls == []


def test_the_record_is_written_before_bd_deletes_and_holds_every_issue(tmp_path):
    board = _board()
    path = tmp_path / "rec" / "r.json"
    out = spec_delete.execute(board, "sz-m1", confirm="sz-m1", record=path, by="user")
    assert sorted(out["deleted"]) == ["e1", "e1.1", "e1.2"] and out["remaining"] == []
    verbs = [c[0] for c in board.calls]
    assert verbs.index("show") < verbs.index("delete")
    delete = next(c for c in board.calls if c[0] == "delete")
    assert "--force" in delete and "--cascade" not in delete
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["spec"] == "sz-m1" and doc["deleted_by"] == "user"
    assert sorted(i["id"] for i in doc["issues"]) == ["e1", "e1.1", "e1.2"]
    assert doc["issues"][0]["comments"], "the record keeps the comments"
    assert set(board.rows) == {"o1", "o2"}


def test_a_refused_deletion_writes_no_record(tmp_path):
    board = _board()
    board.rows["e1.1"].update(status="in_progress")
    with pytest.raises(spec_delete.SpecDeleteError) as caught:
        spec_delete.execute(board, "sz-m1", confirm="sz-m1", record=tmp_path / "r.json")
    assert caught.value.preview["refusals"][0]["code"] == "in_progress"
    assert not (tmp_path / "r.json").exists()
    assert not [c for c in board.calls if c[0] == "delete"]


def test_a_large_set_is_deleted_in_runs_under_the_command_line_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(spec_delete, "CHUNK_CHARS", 8)
    board = _board()
    out = spec_delete.execute(board, "sz-m1", confirm="sz-m1", record=tmp_path / "r.json")
    deletes = [c for c in board.calls if c[0] == "delete"]
    assert len(deletes) > 1 and out["remaining"] == []
    p = spec_delete.preview(Board(_spec_rows()), "sz-m1")
    assert p["dry_run"] is None, "a split set is not dry-run in halves"


def test_an_empty_set_is_refused(tmp_path):
    with pytest.raises(spec_delete.SpecDeleteError, match="이슈가 없다"):
        spec_delete.execute(_board(), "nope", confirm="nope", record=tmp_path / "r.json")


def test_the_record_path_names_board_spec_and_time(tmp_path):
    import datetime as dt
    p = spec_delete.record_path(tmp_path, "shelter zero", "sz/m1",
                                dt.datetime(2026, 12, 8, 1, 2, 3, tzinfo=dt.timezone.utc))
    assert p == tmp_path / "spec-deletions" / "shelter_zero-sz_m1-20261208T010203Z.json"


# ------------------------------------------------------------ the policy


@pytest.mark.parametrize("argv", [
    ["delete", "a-1", "a-2", "--dry-run"],
    ["delete", "a-1", "--force", "--json"],
    ["delete", "a-1", "-f"],
])
def test_the_delete_shapes_spec_delete_writes_are_allowed(argv):
    assert cli_beads.call_policy_reason(argv, door="daemon") is None


@pytest.mark.parametrize("argv", [
    ["delete", "a-1", "a-2", "--dry-run"],
    ["delete", "a-1", "--force"],
])
def test_delete_is_refused_from_a_shell(argv, tmp_path):
    """``claunch beads delete`` would skip the confirmation, the record and
    the refusals, which live in spec_delete -- so the shell door refuses even
    the shapes the daemon's door allows, before any board is touched."""
    reason = cli_beads.call_policy_reason(argv)
    assert reason is not None and "daemon door" in reason and "claunch spec delete" in reason
    with pytest.raises(cli_beads.BeadsError, match="daemon door"):
        cli_beads.check_call_policy(argv)


@pytest.mark.parametrize("argv,phrase", [
    (["delete", "a-1"], "none of"),
    (["delete", "a-1", "--cascade", "--force"], "--cascade"),
    (["delete", "--from-file", "ids.txt", "--force"], "--from-file"),
    (["delete", "--force"], "no issue id"),
    (["--sandbox", "delete", "a-1", "--force"], "--sandbox"),
])
def test_every_other_delete_shape_is_refused(argv, phrase):
    reason = cli_beads.call_policy_reason(argv, door="daemon")
    assert reason is not None and phrase in reason, reason


def test_delete_names_its_call_site():
    row = next(r for r in cli_beads.BOARD_CALL_ALLOWED if r["verb"] == "delete")
    assert "spec_delete.py" in row["where"] and row["call_sites"] == "code"
    assert row["doors"] == ("daemon",)
    others = [r["verb"] for r in cli_beads.BOARD_CALL_ALLOWED if "doors" in r]
    assert others == ["delete"], "every other verb is open at both doors"


# ------------------------------------------------------------ the routes


class DaemonBeads:
    """The daemon's ``Board.br`` door over a fake board: the policy is read
    as the daemon reads it, and only ``delete`` is expected here (reads go
    through the epic manager's ``claunch beads`` board)."""

    def __init__(self, board):
        self.board, self.calls = board, []

    async def br(self, root, args, **_kw):
        self.calls.append(list(args))
        assert args[0] == "delete", args
        reason = cli_beads.call_policy_reason(args, door="daemon")
        if reason is not None:
            raise cli_beads.call_policy_refusal(reason)
        return self.board.run(args)


def _run(scenario, board, **install):
    async def go():
        app = web.Application()
        app["beads"] = DaemonBeads(board)
        fleet_api.install(app, backend=lambda *a, **k: FakeBackend(), board=lambda _d: board,
                          queue_timer=False, **install)
        async with TestClient(TestServer(app)) as client:
            async def call(path, body=None, status=200, headers=None):
                r = await client.request("POST", "/api/fleet/" + path, json=body,
                                         headers=headers)
                assert r.status == status, await r.text()
                return await r.json()
            await scenario(call, app)
    asyncio.run(go())


def _workspace(tmp_path, name="ws"):
    d = tmp_path / name
    d.mkdir()
    return workspaces.add(str(d), name=name).path


def test_the_route_previews_deletes_and_settles_the_fleet(home, tmp_path):
    _workspace(tmp_path)
    board = _board()
    proposals = fleet_proposals.FleetProposals()
    queue = milestone_queue.MilestoneQueue()

    async def scenario(call, app):
        prop = proposals.submit(session=fleet_proposals.SPEC_IMPORT, preset="milestone",
                                launch={"workspace": "ws", "inputs": {"epic": "sz-m1"}},
                                supersede=False, reason="r")
        queue.rows.append({"id": "mq-1", "name": "sz-m1", "status": milestone_queue.RUNNING,
                           "workspace": "ws"})
        pre = await call("epics/sz-m1/delete-preview", {"workspace": "ws"})
        p = pre["preview"]
        assert p["count"] == 3 and p["ok"] is True
        assert p["fleet"]["proposals"] == [{"id": prop["id"], "status": "pending"}]
        assert board.rows.get("e1"), "a preview deletes nothing"

        bad = await call("epics/sz-m1/delete", {"workspace": "ws", "confirm": "x"}, status=400)
        assert "확인 문구" in bad["error"] and "e1" in board.rows

        out = await call("epics/sz-m1/delete", {"workspace": "ws", "confirm": "sz-m1"})
        assert out["ok"] is True and out["count"] == 3
        assert out["fleet"] == {"declined": [prop["id"]], "queue_ended": ["mq-1"]}
        assert proposals.get(prop["id"])["status"] == fleet_proposals.DECLINED
        assert queue.rows[0]["status"] == milestone_queue.FAILED
        rec = out["record"]
        assert rec.startswith(str(paths.daemon_dir() / "spec-deletions" / "ws-sz-m1-"))
        assert json.loads(open(rec, encoding="utf-8").read())["spec"] == "sz-m1"
        assert set(board.rows) == {"o1", "o2"}
        door = app["beads"].calls
        assert [c[0] for c in door] == ["delete", "delete"], "dry run and deletion, both at the daemon door"
        assert "--dry-run" in door[0] and "--force" in door[1]
    _run(scenario, board, proposals=proposals, queue=queue)


def test_a_live_scheduler_or_an_agent_cannot_delete(home, tmp_path, monkeypatch):
    _workspace(tmp_path)
    board = _board()
    monkeypatch.setattr(fleet_api.fleet_launches, "list_records", lambda limit=50: [
        {"id": "fl-1", "preset": "milestone", "ok": True, "mesh": "m", "sessions": ["sched-1"],
         "inputs": {"epic": "sz-m1"}}])
    monkeypatch.setattr(fleet_api.fleet_status, "_default_lookup",
                        lambda _app: lambda name: {"status": "running"} if name == "sched-1" else None)

    async def scenario(call, app):
        pre = await call("epics/sz-m1/delete-preview", {"workspace": "ws"})
        assert pre["preview"]["ok"] is False
        assert "sched-1" in pre["preview"]["fleet"]["blocking"][0]
        out = await call("epics/sz-m1/delete", {"workspace": "ws", "confirm": "sz-m1"},
                         status=409)
        assert "sched-1" in out["error"]
        agent = {actors.HEADER: actors.header_value(actors.AGENT, "w1")}
        await call("epics/sz-m1/delete", {"workspace": "ws", "confirm": "sz-m1"},
                   status=403, headers=agent)
        assert "e1" in board.rows
    _run(scenario, board)


def test_a_live_assignee_is_read_from_the_session_manager(home, tmp_path, monkeypatch):
    _workspace(tmp_path)
    board = _board()
    board.rows["e1.1"]["assignee"] = "w7"
    monkeypatch.setattr(fleet_api.fleet_status, "_default_lookup",
                        lambda _app: lambda name: {"status": "running"} if name == "w7" else None)

    async def scenario(call, app):
        out = await call("epics/sz-m1/delete", {"workspace": "ws", "confirm": "sz-m1"},
                         status=400)
        assert "w7" in out["error"]
        assert out["preview"]["refusals"][0]["code"] == "live_assignee"
    _run(scenario, board)
