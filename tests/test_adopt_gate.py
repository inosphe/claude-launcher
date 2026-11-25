"""An agent's adoption of a session outside its own subtree waits for a
person, with no deadline (claunch-v5cav.2).

The user's spec: a session agent asks, through an MCP tool, for a given
session to become its child; the request goes up the notification channel
and only the person's approval moves anything; the wait never times out.

What these pin:

* the gate: filing moves nothing and carries no deadline; approve moves the
  target under the asker through the injected move and tells the asker, the
  moved session and its former parent; reject moves nothing; a failed move is
  reported as failed; one open request per target (the same asker gets its
  request back, another is refused); the refusals no answer could fix;
* no expiry: a request filed long ago is still pending after a reload, and an
  interrupted move comes back as pending;
* the re-check at approval: an asker or target that exited while the request
  waited closes it as moot without moving anything;
* the routes: 202 pending, then approve moves the session as the operator's
  reparent and opens the mesh edges; reject leaves the tree alone;
* the tool: the caller is the asker.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import time

import pytest

from claude_launcher import store
from claude_launcher.daemon import adopt_gate
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_daemon_wedge import _stub_connect


# --------------------------------------------------------------------------- #
# the gate, against a fake tree
# --------------------------------------------------------------------------- #
class _S:
    def __init__(self, name, parent=None, *, exited=False, held=False,
                 quick_fork_of=None, role=""):
        self.sdef = SessionDef(name=name, harness="py", cwd=f"/w/{name}",
                               parent=parent, quick_fork_of=quick_fork_of, role=role)
        self.exited = exited
        self.held_at = "2020-01-01T00:00:00+00:00" if held else None


class _Tree:
    """boss (root), lead -> (w1 -> w1a, w2), boss -> b1."""

    def __init__(self):
        self.sessions = {}
        for name, parent in (("boss", None), ("lead", None), ("w1", "lead"),
                             ("w1a", "w1"), ("w2", "lead"), ("b1", "boss")):
            self.sessions[name] = _S(name, parent)

    def get(self, name):
        if name not in self.sessions:
            raise ManagerError(f"no session named {name!r}")
        return self.sessions[name]

    def descendants(self, name):
        out, todo = [], [name]
        while todo:
            cur = todo.pop()
            for s in self.sessions.values():
                if s.sdef.parent == cur:
                    out.append(s.sdef.name)
                    todo.append(s.sdef.name)
        return out


def _gate(tmp_path, tree=None, *, move_error=None):
    tree = tree or _Tree()
    told = []
    moved = []

    async def move(child, parent):
        if move_error:
            raise ManagerError(move_error)
        moved.append((child, parent))
        previous = tree.sessions[child].sdef.parent
        node = tree.sessions[child]
        node.sdef = dataclasses.replace(node.sdef, parent=parent)
        return {"session": child, "parent": parent, "previous": previous,
                "depth": 1, "connected": [{"mesh": "team", "a": child, "b": previous}]}

    gate = adopt_gate.AdoptGate(
        manager=tree, path=tmp_path / adopt_gate.FILE,
        notify=lambda to, msg: told.append((to, msg)) or True, move=move,
    )
    return gate, tree, told, moved


def test_filing_moves_nothing_and_has_no_deadline(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1", reason="it works my area")
    assert rec["status"] == adopt_gate.PENDING
    assert rec["target_parent"] == "lead"
    assert not any("deadline" in k or "expires" in k for k in rec)
    assert tree.sessions["w1"].sdef.parent == "lead"
    assert moved == [] and told == []
    on_disk = json.loads((tmp_path / adopt_gate.FILE).read_text(encoding="utf-8"))
    assert [r["id"] for r in on_disk] == [rec["id"]]
    reply = adopt_gate.pending_reply(rec)
    assert reply["pending"] is True and reply["adopt_request"] == rec["id"]
    assert "no deadline" in reply["note"]


def test_approve_moves_the_target_and_tells_all_three(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1", reason="r")
    out = asyncio.run(gate.approve(rec["id"], decided_by="web"))
    assert out["status"] == adopt_gate.APPROVED
    assert out["previous"] == "lead" and out["connected"]
    assert moved == [("w1", "boss")]
    assert tree.sessions["w1"].sdef.parent == "boss"
    to = [t for t, _ in told]
    assert to == ["boss", "w1", "lead"]
    assert told[0][1].startswith(f"[claunch adopt-request {rec['id']}] approved")
    assert "under boss" in told[1][1] and "report to it" in told[1][1]
    assert "no longer your child" in told[2][1]
    # a second press finds nothing pending
    assert asyncio.run(gate.approve(rec["id"])) is None


def test_a_top_level_target_has_no_former_parent_to_tell(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="lead")
    asyncio.run(gate.approve(rec["id"]))
    assert [t for t, _ in told] == ["boss", "lead"]
    assert "top-level" in told[0][1]


def test_reject_moves_nothing_and_tells_the_asker(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1")
    out = gate.reject(rec["id"])
    assert out["status"] == adopt_gate.REJECTED
    assert moved == [] and tree.sessions["w1"].sdef.parent == "lead"
    assert told == [("boss", told[0][1])] and "rejected" in told[0][1]
    assert gate.reject(rec["id"]) is None


def test_a_refused_move_is_reported_as_failed(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path, move_error="would put a session 9 level(s) deep")
    rec = gate.submit(session="boss", target="w1")
    out = asyncio.run(gate.approve(rec["id"]))
    assert out["status"] == adopt_gate.FAILED and "9 level" in out["error"]
    assert tree.sessions["w1"].sdef.parent == "lead"
    assert [t for t, _ in told] == ["boss"] and "failed" in told[0][1]


def test_one_open_request_per_target(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path)
    first = gate.submit(session="boss", target="w1")
    again = gate.submit(session="boss", target="w1", reason="asked twice")
    assert again["id"] == first["id"] and again["existing"] is True
    with pytest.raises(adopt_gate.GateRefused) as exc:
        gate.submit(session="b1", target="w1")
    assert exc.value.status == 409 and first["id"] in str(exc.value)
    # once settled, a new ask is a new request
    gate.reject(first["id"])
    assert gate.submit(session="b1", target="w1")["id"] != first["id"]


@pytest.mark.parametrize("session,target,status,match", [
    ("boss", "boss", 400, "itself"),
    ("boss", "b1", 409, "reparent"),          # already under the asker
    ("w1a", "lead", 400, "cycle"),            # the asker is under the target
    ("boss", "nope", 404, "no session"),
    ("nope", "w1", 404, "no session"),
    ("boss", "gone", 400, "exited"),
    ("boss", "fork", 403, "quick-fork"),
    ("dead", "w1", 400, "exited"),
])
def test_refusals(home, tmp_path, session, target, status, match):
    tree = _Tree()
    tree.sessions["gone"] = _S("gone", "lead", exited=True)
    tree.sessions["fork"] = _S("fork", None, quick_fork_of="lead")
    tree.sessions["dead"] = _S("dead", None, exited=True)
    gate, *_ = _gate(tmp_path, tree)
    with pytest.raises(adopt_gate.GateRefused) as exc:
        gate.submit(session=session, target=target)
    assert exc.value.status == status
    assert match in str(exc.value)
    assert gate.records == {}


def test_an_old_request_is_still_pending_after_a_reload(home, tmp_path):
    """No deadline: nothing ages a request out, and a daemon restart keeps it."""
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1")
    gate.records[rec["id"]]["requested_at"] = "2000-01-01T00:00:00+00:00"
    gate._save()
    reloaded = adopt_gate.AdoptGate(manager=tree, path=tmp_path / adopt_gate.FILE)
    rows = reloaded.list()
    assert [(r["id"], r["status"]) for r in rows] == [(rec["id"], adopt_gate.PENDING)]
    assert reloaded.get(rec["id"])["status"] == adopt_gate.PENDING
    # the gate has no clock of its own to arm
    assert not hasattr(reloaded, "start") and not hasattr(reloaded, "tick")


def test_an_interrupted_move_comes_back_pending(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1")
    gate.records[rec["id"]]["status"] = adopt_gate.MOVING
    gate._save()
    reloaded = adopt_gate.AdoptGate(manager=tree, path=tmp_path / adopt_gate.FILE)
    assert reloaded.get(rec["id"])["status"] == adopt_gate.PENDING


@pytest.mark.parametrize("who", ["boss", "w1"])
def test_approval_rechecks_and_closes_moot(home, tmp_path, who):
    """The wait can be long: an asker or target that exited meanwhile closes
    the request at the press, and nothing moves."""
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1")
    # held: a stopped session the list's reconcile leaves pending, so the
    # approve itself is what notices it
    tree.sessions[who].exited = True
    tree.sessions[who].held_at = "2020-01-01T00:00:00+00:00"
    assert gate.list()[0]["status"] == adopt_gate.PENDING
    out = asyncio.run(gate.approve(rec["id"]))
    assert out["status"] == adopt_gate.MOOT and who in out["note"]
    assert moved == [] and tree.sessions["w1"].sdef.parent == "lead"
    assert [t for t, _ in told] == ["boss"] and "closed" in told[0][1]


def test_a_target_that_exited_closes_the_request_when_read(home, tmp_path):
    gate, tree, told, moved = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1")
    tree.sessions["w1"].exited = True
    assert gate.get(rec["id"])["status"] == adopt_gate.MOOT
    assert [t for t, _ in told] == ["boss"]


def test_only_the_asker_withdraws(home, tmp_path):
    gate, *_ = _gate(tmp_path)
    rec = gate.submit(session="boss", target="w1")
    with pytest.raises(adopt_gate.GateRefused) as exc:
        gate.withdraw(rec["id"], session="lead")
    assert exc.value.status == 403
    assert gate.withdraw(rec["id"], session="boss")["status"] == adopt_gate.WITHDRAWN


# --------------------------------------------------------------------------- #
# the routes, against a real manager and mesh
# --------------------------------------------------------------------------- #
CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)
BEARER = {"Authorization": "Bearer sekrit"}


def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )


async def _serve(mgr, mm):
    from aiohttp.test_utils import TestClient, TestServer

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return app, client


def test_the_routes_wait_then_move_on_approval(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = await _serve(mgr, mm)
        told = []
        app["adopt_gate"]._notify = lambda to, msg: told.append((to, msg)) or True
        try:
            mm.create("team")
            for name, parent in (("boss", None), ("lead", None), ("w1", "lead"),
                                 ("w2", "lead")):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path),
                                      parent=parent))
                await mm.join("team", name, handle=name)

            resp = await client.post("/api/sessions/w1/adopt",
                                     json={"session": "boss", "reason": "my area"},
                                     headers=BEARER)
            assert resp.status == 202, await resp.text()
            body = await resp.json()
            assert body["pending"] is True
            rid = body["adopt_request"]
            assert mgr.get("w1").sdef.parent == "lead"

            listed = await (await client.get("/api/adopt-requests", headers=BEARER)).json()
            assert [(r["id"], r["status"]) for r in listed["requests"]] == [(rid, "pending")]

            resp = await client.post(f"/api/adopt-requests/{rid}/approve", headers=BEARER)
            assert resp.status == 200, await resp.text()
            out = (await resp.json())
            assert out["ok"] is True and out["request"]["previous"] == "lead"
            assert mgr.get("w1").sdef.parent == "boss"
            # the reparent route's mesh work: the edge to the former parent
            # is recorded so the move does not cut it
            assert {"mesh": "team", "a": "w1", "b": "lead"} in out["request"]["connected"]
            assert [t for t, _ in told] == ["boss", "w1", "lead"]
            kids = await (await client.get("/api/sessions/boss/children", headers=BEARER)).json()
            assert [c["name"] for c in kids["children"]] == ["w1"]

            # reject: nothing moves
            resp = await client.post("/api/sessions/w2/adopt", json={"session": "boss"},
                                     headers=BEARER)
            rid2 = (await resp.json())["adopt_request"]
            resp = await client.post(f"/api/adopt-requests/{rid2}/reject", headers=BEARER)
            assert resp.status == 200
            assert mgr.get("w2").sdef.parent == "lead"
            resp = await client.post(f"/api/adopt-requests/{rid2}/approve", headers=BEARER)
            assert resp.status == 409

            # a session already under the asker is the reparent tool's
            resp = await client.post("/api/sessions/w1/adopt", json={"session": "boss"},
                                     headers=BEARER)
            assert resp.status == 409 and "reparent" in (await resp.json())["error"]
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the tool: the caller is the asker
# --------------------------------------------------------------------------- #
def test_the_tool_files_the_request_as_the_caller(home, monkeypatch):
    from claude_launcher import mesh_mcp

    posted = []

    class Client:
        def post(self, path, body, **kw):
            posted.append((path, body))
            return {"pending": True, "adopt_request": "abc"}

    _stub_connect(monkeypatch, mesh_mcp.daemon_client, Client)
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    out = mesh_mcp.call_tool("adopt", {"session": "w1", "reason": "my area"})
    assert out["pending"] is True
    assert posted == [("/api/sessions/w1/adopt", {"session": "boss", "reason": "my area"})]
    with pytest.raises(mesh_mcp.MeshMcpError):
        mesh_mcp.call_tool("adopt", {})
    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "adopt")
    assert "no deadline" in tool["description"]
