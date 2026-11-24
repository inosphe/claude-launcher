"""``reparent``: the tree edit ``spawn`` fixes at birth, made after the fact.

A lead whose workers crowded into one area wants a nested worker to own it —
collect their branches, request one integration — without killing and
respawning sessions that hold live conversations, worktrees and cflow runs.
The tree is one field on each definition (``SessionDef.parent``), so the move
is cheap; what this file pins is the guards around it, the route that exposes
it, the mesh edge the route opens, and the tool that sends the caller as the
actor.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import time

import pytest

from claude_launcher import store
from claude_launcher.cflow import responders
from claude_launcher.daemon import db, paths
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_daemon_wedge import _stub_connect


# --------------------------------------------------------------------------- #
# the manager: guards around one field
# --------------------------------------------------------------------------- #
class _Fake:
    """Enough of a session for the tree walks and for ``persist``."""

    exit_code = None
    pid = None
    created_at = 0.0
    last_output_at = 0.0
    # When a person last looked in and last typed here. persist() records
    # both, so a double that leaves them off makes persist() raise rather
    # than fail an assertion — which reads as a defect in the tree walk.
    last_visited_at = None
    last_input_at = None
    exited_at = None
    # Archive is a retained record's lifecycle marker, and persist()
    # records it beside the stamps above. Session and DeadSession both
    # set it in __init__ (None until archive stamps one), so a double
    # that omits it is the only thing that can make that read raise.
    archived_at = None

    def __init__(self, name: str, parent, exited: bool = False):
        self.sdef = SessionDef(name=name, harness="py", parent=parent)
        self.exited = exited

    def status(self, threshold=None) -> str:
        # persist() asks what each session was doing, to record whether a
        # restart interrupted a turn here (see daemon/resume.py).
        return "exited" if self.exited else "idle"

    def delivery_held(self) -> bool:
        # ...and whether a person had pinned it shut, which persist() records
        # for the same reason: the setting is theirs, and a restart is not a
        # decision to undo it.
        return False


def _tree() -> SessionManager:
    """lead -> (w1 -> w1a, w2), plus a root ``solo``."""
    mgr = SessionManager(idle_threshold=1.0, scrollback=10, restore_default=False)
    for name, parent in (
        ("lead", None), ("w1", "lead"), ("w2", "lead"), ("w1a", "w1"), ("solo", None),
    ):
        mgr._sessions[name] = _Fake(name, parent)
    return mgr


def test_a_move_takes_the_subtree_along_and_is_persisted(home):
    mgr = _tree()
    out = mgr.reparent("w1", "w2")
    assert out == {"session": "w1", "parent": "w2", "previous": "lead", "depth": 2}
    assert mgr.children("lead") == ["w2"]
    assert mgr.children("w2") == ["w1"]
    assert mgr.descendants("w2") == ["w1", "w1a"]
    assert mgr.depth("w1a") == 3  # one deeper than before, with its parent
    # the daemon's next restart reads the same tree
    saved = db.open_default().load_all()
    assert {e["def"]["name"]: e["def"]["parent"] for e in saved}["w1"] == "w2"


def test_a_cycle_is_refused(home):
    mgr = _tree()
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("lead", "w1a")  # under its own grandchild
    assert "cycle" in str(exc.value)
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("lead", "lead")
    assert "own parent" in str(exc.value)
    assert mgr.children("w1a") == []  # nothing moved


def test_an_exited_parent_is_refused(home):
    """A subtree hung from a dead session is a subtree nobody commands — the
    same reason an exited session is refused a spawn."""
    mgr = _tree()
    mgr._sessions["w2"] = _Fake("w2", "lead", exited=True)
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("w1", "w2")
    assert "has exited" in str(exc.value)
    assert mgr.get("w1").sdef.parent == "lead"


def test_escalate_to_an_explicit_parent_moves_the_live_children_only(home):
    """The merge path (claunch-dsqhp): a quick-fork's live children follow the
    work to the session that took the wrap-up. The copy's own record stays,
    so an exited child still names a session that exists and is left alone."""
    mgr = _tree()
    mgr._sessions["w1a"] = _Fake("w1a", "w1", exited=True)
    assert mgr.escalate_children("lead", to="solo") == ["w1", "w2"]
    assert mgr.get("w1").sdef.parent == "solo"
    assert mgr.get("w2").sdef.parent == "solo"
    assert mgr.get("w1a").sdef.parent == "w1"


def test_escalate_to_clears_the_orphan_mark_as_reparent_does(home):
    """claunch-ikiys marks a child whose parent record was dropped; a move to
    an explicit parent re-draws the edge, so the mark goes with it."""
    mgr = _tree()
    mgr._sessions["w1"].sdef = dataclasses.replace(
        mgr._sessions["w1"].sdef, orphan_of="gone")
    assert mgr.escalate_children("lead", to="solo") == ["w1", "w2"]
    assert mgr.get("w1").sdef.orphan_of is None


def test_adoptable_children_answers_without_moving(home):
    """What the merge asks before it writes the report: the same list and the
    same refusals as the move, with nothing changed."""
    mgr = _tree()
    assert mgr.adoptable_children("lead", "solo") == ["w1", "w2"]
    assert mgr.get("w1").sdef.parent == "lead"
    with pytest.raises(ManagerError) as exc:
        mgr.adoptable_children("lead", "w1a")
    assert "cycle" in str(exc.value)


def test_escalate_to_refuses_a_cycle_an_exited_target_and_itself(home):
    mgr = _tree()
    with pytest.raises(ManagerError) as exc:
        mgr.escalate_children("lead", to="w1a")  # under the children it moves
    assert "cycle" in str(exc.value)
    with pytest.raises(ManagerError) as exc:
        mgr.escalate_children("lead", to="lead")
    assert "own parent" in str(exc.value)
    mgr._sessions["solo"] = _Fake("solo", None, exited=True)
    with pytest.raises(ManagerError) as exc:
        mgr.escalate_children("lead", to="solo")
    assert "has exited" in str(exc.value)
    assert mgr.get("w1").sdef.parent == "lead"  # nothing moved


def test_the_depth_limit_holds_for_the_deepest_session_moved(home):
    """``spawn.max_depth`` is hard, and a move must not carry a subtree past
    it: the check is on the deepest session that would end up under the new
    parent, not on the one named."""
    mgr = _tree()
    mgr._sessions["s1"] = _Fake("s1", "solo")
    mgr._sessions["s2"] = _Fake("s2", "s1")  # solo -> s1 -> s2, height 2
    # default max_depth is 3 (root at 0): under w1a (depth 2) s2 would sit at 5
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("solo", "w1a")
    assert "5 level(s) deep" in str(exc.value)
    assert "spawn.max_depth" in str(exc.value)
    assert mgr.get("solo").sdef.parent is None
    # under lead (depth 0) s2 lands exactly on the limit — allowed
    mgr.reparent("solo", "lead")
    assert mgr.depth("s2") == 3


def test_authority_runs_down_the_tree_for_an_actor(home):
    """An agent hands over only what it spawned, and only to itself or to a
    session it spawned; an operator (no actor) is not scoped."""
    mgr = _tree()
    # a sibling cannot adopt a sibling
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("w2", "w1", actor="w1")
    assert "does not command 'w2'" in str(exc.value)
    # nobody can move itself
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("w2", "w1", actor="w2")
    assert "cannot move itself" in str(exc.value)
    # the lead may not push its worker under a stranger
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("w1", "solo", actor="lead")
    assert "does not command 'solo'" in str(exc.value)
    # nor adopt a stranger
    with pytest.raises(ManagerError) as exc:
        mgr.reparent("solo", "w1", actor="lead")
    assert "does not command 'solo'" in str(exc.value)
    # the lead hands its worker to a nested worker it spawned
    assert mgr.reparent("w2", "w1", actor="lead")["parent"] == "w1"
    # and pulls a grandchild back up under itself (parent == actor)
    assert mgr.reparent("w1a", "lead", actor="lead")["previous"] == "w1"
    assert mgr.children("lead") == ["w1", "w1a"]
    # an operator is not scoped at all
    assert mgr.reparent("solo", "w2")["depth"] == 3


# --------------------------------------------------------------------------- #
# the route: the move, the mesh edge it opens, the status it answers with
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
    return client


def _edges(info: dict) -> dict:
    return {
        frozenset((e["a"], e["b"])): bool(e.get("enabled"))
        for e in info.get("member_links") or []
    }


def test_the_route_moves_the_session_and_opens_the_parent_edge(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, parent in (
                ("lead", None), ("mid", "lead"), ("w1", "lead"), ("w2", "lead"),
            ):
                mgr.create(
                    SessionDef(name=name, harness="py", cwd=str(tmp_path), parent=parent)
                )
                await mm.join("team", name, handle=name)
            # A spawn-shaped star. Reach is computed by the link strategy
            # (daemon/mesh_strategy.py, claunch's `member_links`), not read
            # from a stored edge table: every worker reaches its parent by
            # rule 2, and two children of the same parent reach each other by
            # rule 6 (siblings), so w1 reaches mid before the move as well.
            before = _edges(await (await client.get("/api/mesh/team", headers=BEARER)).json())
            assert before.get(frozenset(("w1", "lead")))
            assert before.get(frozenset(("w1", "mid")))

            resp = await client.post(
                "/api/sessions/w1/parent",
                json={"parent": "mid", "actor": "lead"},
                headers=BEARER,
            )
            assert resp.status == 200, await resp.text()
            body = await resp.json()
            assert body["session"] == "w1" and body["parent"] == "mid"
            assert body["previous"] == "lead" and body["depth"] == 2
            # The move itself makes w1 a child of mid, and rule 2 connects a
            # direct parent/child pair, so there is no new edge to write. The
            # old edge does need writing: after the move neither rule 2 nor
            # the sibling rule explains w1 to lead any more, so the route
            # records it rather than letting it fall away.
            assert body["connected"] == [{"mesh": "team", "a": "w1", "b": "lead"}]
            assert mgr.get("w1").sdef.parent == "mid"
            after = _edges(await (await client.get("/api/mesh/team", headers=BEARER)).json())
            assert after.get(frozenset(("w1", "mid")))
            assert after.get(frozenset(("w1", "lead")))
            # ...and the tree the children route reports follows
            kids = await (await client.get("/api/sessions/mid/children", headers=BEARER)).json()
            assert [c["name"] for c in kids["children"]] == ["w1"]

            # a repeat says the move, but opens nothing new
            resp = await client.post(
                "/api/sessions/w1/parent", json={"parent": "mid"}, headers=BEARER
            )
            assert resp.status == 200
            assert (await resp.json())["connected"] == []

            # a sibling asking is refused with the authority rule
            resp = await client.post(
                "/api/sessions/w2/parent",
                json={"parent": "mid", "actor": "w1"},
                headers=BEARER,
            )
            assert resp.status == 403
            assert "does not command" in (await resp.json())["error"]
            assert mgr.get("w2").sdef.parent == "lead"
            # an unknown session, a cycle, a missing parent
            resp = await client.post(
                "/api/sessions/nope/parent", json={"parent": "mid"}, headers=BEARER
            )
            assert resp.status == 404
            resp = await client.post(
                "/api/sessions/lead/parent", json={"parent": "w1"}, headers=BEARER
            )
            assert resp.status == 400
            assert "cycle" in (await resp.json())["error"]
            resp = await client.post("/api/sessions/w2/parent", json={}, headers=BEARER)
            assert resp.status == 400
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_second_move_keeps_every_edge_it_has_left(home, tmp_path):
    """Each move keeps the edge to the parent it leaves, not only the first.

    Reach is computed by the link strategy, so the pair a move leaves behind
    is explained by nothing once the tree changes: a former parent is no
    longer a parent, and it is not a sibling of the child either. The route
    records that pair; this pins that the second move does the same for the
    parent it leaves, and that the first one stays recorded rather than being
    dropped ("a repeat says the move, but opens nothing new" is the other
    half, pinned by the test above).
    """
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, parent in (
                ("lead", None), ("mid", "lead"), ("w1", "lead"), ("w2", "lead"),
            ):
                mgr.create(
                    SessionDef(name=name, harness="py", cwd=str(tmp_path), parent=parent)
                )
                await mm.join("team", name, handle=name)

            body = await (
                await client.post(
                    "/api/sessions/w1/parent", json={"parent": "mid"}, headers=BEARER
                )
            ).json()
            assert body["connected"] == [{"mesh": "team", "a": "w1", "b": "lead"}]

            body = await (
                await client.post(
                    "/api/sessions/w1/parent", json={"parent": "w2"}, headers=BEARER
                )
            ).json()
            assert body["connected"] == [{"mesh": "team", "a": "w1", "b": "mid"}]

            edges = _edges(
                await (await client.get("/api/mesh/team", headers=BEARER)).json()
            )
            assert edges.get(frozenset(("w1", "lead")))
            assert edges.get(frozenset(("w1", "mid")))
            assert edges.get(frozenset(("w1", "w2")))
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_cut_held_while_parent_and_child_survives_the_move(home, tmp_path):
    """A pair cut before the move stays cut afterwards.

    The link strategy checks the structural rules before either list, so a
    blacklist entry on a parent/child pair is inert while the tree says they
    are parent and child — disconnecting them there writes the decision down
    but reads back as connected. The move is what makes it bite: the pair is
    no longer parent/child, so the blacklist is now the only word on it. The
    route must not lift that word to keep the old edge open, and it must not
    report the pair as kept — there is nothing there to keep open.
    """
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, parent in (("lead", None), ("mid", "lead"), ("w1", "lead")):
                mgr.create(
                    SessionDef(name=name, harness="py", cwd=str(tmp_path), parent=parent)
                )
                await mm.join("team", name, handle=name)

            resp = await client.patch(
                "/api/mesh/team/members/w1/links/lead",
                json={"enabled": False, "reason": "talking to nobody but mid"},
                headers=BEARER,
            )
            assert resp.status == 200, await resp.text()
            # rule 2 still covers the pair, so the roster reads connected:
            # the cut is recorded, not yet in force.
            before = _edges(
                await (await client.get("/api/mesh/team", headers=BEARER)).json()
            )
            assert before.get(frozenset(("w1", "lead"))) is True

            body = await (
                await client.post(
                    "/api/sessions/w1/parent", json={"parent": "mid"}, headers=BEARER
                )
            ).json()
            assert body["parent"] == "mid" and body["previous"] == "lead"
            assert body["connected"] == []

            after = _edges(
                await (await client.get("/api/mesh/team", headers=BEARER)).json()
            )
            assert after.get(frozenset(("w1", "lead"))) is False
            assert after.get(frozenset(("w1", "mid"))) is True
            strategy = mm.get("team").link_strategy
            assert strategy.entry("w1", "lead")[0] == "blacklist"
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the tool: the caller is the actor, always
# --------------------------------------------------------------------------- #
def test_the_tool_sends_the_caller_as_the_actor(home, monkeypatch):
    from claude_launcher import mesh_mcp

    posted = []

    class Client:
        def post(self, path, body, **kw):
            posted.append((path, body))
            return {"session": "w1", "parent": "mid", "previous": "lead", "depth": 2}

    _stub_connect(monkeypatch, mesh_mcp.daemon_client, Client)
    monkeypatch.setenv("CLAUNCH_SESSION", "lead")
    out = mesh_mcp.call_tool("reparent", {"session": "w1", "parent": "mid"})
    assert out["parent"] == "mid"
    # the route is the child's; the actor is this session — the tool cannot
    # express "move it as somebody else"
    assert posted == [("/api/sessions/w1/parent", {"parent": "mid", "actor": "lead"})]
    with pytest.raises(mesh_mcp.MeshMcpError):
        mesh_mcp.call_tool("reparent", {"session": "w1"})
    assert [t["name"] for t in mesh_mcp.TOOLS if t["name"] == "reparent"] == ["reparent"]


# --------------------------------------------------------------------------- #
# after the move: the reads that have to be live, and the one that is not
# --------------------------------------------------------------------------- #
def test_every_read_of_the_tree_follows_the_move(home, tmp_path):
    """The move is one field; what makes it a *re-parenting* is that nothing
    downstream kept a copy of the old answer.

    ``mesh-retopology`` promises a lead that a moved worker now answers to its
    new parent — so the three places that tell anyone who a session reports to
    must all re-derive from ``SessionDef.parent`` rather than from something
    stamped at join or spawn time:

    * the **mesh roster** (``members[].parent``), which is what a delegated
      cflow decision resolves its chain of command from
      (``cflow.responders._ancestors``);
    * the **re-briefing** the child itself reads after a compaction, which
      names its parent and the command that reaches it;
    * **authority** (``SessionManager.commands``) — the new parent may now end
      and re-parent the session it was handed.

    And the one thing the move does not touch: the child's *existing* briefing
    is already in its context, which is why the skill makes the batch send to
    the moved workers a step and not an option.
    """
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, parent in (("lead", None), ("mid", "lead"), ("w1", "lead")):
                mgr.create(
                    SessionDef(name=name, harness="py", cwd=str(tmp_path), parent=parent)
                )
                await mm.join("team", name, handle=name)

            async def roster() -> dict:
                resp = await client.get("/api/mesh/team", headers=BEARER)
                return {
                    str(m["handle"]): m for m in (await resp.json()).get("members") or []
                }

            async def brief(name: str) -> str:
                resp = await client.get(f"/api/sessions/{name}/rebrief", headers=BEARER)
                return (await resp.json()).get("block") or ""

            # before: w1 hangs off the lead everywhere, and mid commands nobody
            assert (await roster())["w1"]["parent"] == "lead"
            assert responders._ancestors(await roster(), "w1") == ["lead"]
            assert "parent: lead" in await brief("w1")
            resp = await client.post(
                "/api/sessions/mid/children/w1/kill", headers=BEARER
            )
            assert resp.status == 403
            assert "may not end 'w1'" in (await resp.json())["error"]

            resp = await client.post(
                "/api/sessions/w1/parent",
                json={"parent": "mid", "actor": "lead"},
                headers=BEARER,
            )
            assert resp.status == 200, await resp.text()

            # after: the roster, the chain a delegated decision walks, and the
            # re-briefing all name mid — nothing had cached "lead"
            rows = await roster()
            assert rows["w1"]["parent"] == "mid"
            assert responders._ancestors(rows, "w1") == ["mid", "lead"]
            block = await brief("w1")
            assert "parent: mid" in block
            assert 'claunch mesh send team mid "..."' in block
            # authority moved *to* mid without leaving the lead: the lead is
            # still above both, which is what makes the delegate move legal in
            # the first place (a worker may only be handed to the actor or to
            # something the actor commands).
            assert mgr.commands("mid", "w1") and mgr.commands("lead", "w1")
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())
