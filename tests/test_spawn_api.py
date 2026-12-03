"""The spawn endpoint end to end: one call, a whole teammate.

``POST /api/sessions/{name}/children`` is where the three features meet — a
child session, its mesh membership, and the topology it starts with. The unit
tests cover each piece; this covers the wiring between them, which is the part
a client cannot get right on its own.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from claude_launcher import lineage, profile, store, workspaces
from claude_launcher.cflow import engine as cflow_engine
from claude_launcher.cflow import state as cflow_state
from claude_launcher.daemon import harness as harness_mod, mesh_roles
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from _tty_echo import NO_TTY_ECHO

# These tests read what a create arranged off its own answer (claunch-6qhv4).
pytestmark = pytest.mark.usefixtures("create_waits")

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)

BEARER = {"Authorization": "Bearer sekrit"}


async def _approved_child_kill(client, parent: str, child: str):
    """An agent's kill of its child waits for a person (claunch-5aysr): the
    route files a request (202) and ends nothing until it is approved. Press
    Approve the way the notification card does and return that answer."""
    resp = await client.post(
        f"/api/sessions/{parent}/children/{child}/kill", headers=BEARER
    )
    assert resp.status == 202, await resp.text()
    body = await resp.json()
    assert body["pending"] is True and body["target"] == child
    return await client.post(
        f"/api/kill-requests/{body['kill_request']}/approve", headers=BEARER
    )


def _register_py_harness(child=CHILD):
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", child]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


def test_score_goal_defaults_creation_children_and_user_rating(home, tmp_path, monkeypatch):
    from claude_launcher.daemon import score_goal

    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        # The HTTP routes launch through launch_async (the spawn runs off the
        # loop, claunch-y9ax9.1).
        launch = mgr.launch_async
        openings = []

        async def record_launch(session, **kwargs):
            openings.append(kwargs.get("opening"))
            return await launch(session, **kwargs)

        monkeypatch.setattr(mgr, "launch_async", record_launch)
        try:
            resp = await client.get("/api/score-goal/defaults", headers=BEARER)
            assert await resp.json() == {"enabled": False}
            resp = await client.put("/api/score-goal/defaults", headers=BEARER, json={"enabled": "yes"})
            assert resp.status == 400
            resp = await client.put("/api/score-goal/defaults", headers=BEARER, json={"enabled": True})
            assert resp.status == 200
            assert store.daemon_config()["score_goal_default"] is True
            resp = await client.post("/api/sessions", headers=BEARER, json={
                "name": "rated", "profile": "py", "cwd": str(tmp_path),
                "task": "do this task", "beads": False,
            })
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["score_goal"] is True
            assert doc["user_reward"] == 0 and doc["user_penalty"] == 0
            # The goal rides the head of the opening itself, ahead of the
            # task — one block, and never a slash command.
            opening = openings[0]
            assert opening.startswith(score_goal.prompt(mgr.get("rated").sdef))
            assert "\n\ndo this task" in opening
            # Scores are no longer set directly: the old PUT route is gone.
            resp = await client.put(
                "/api/sessions/rated/score-goal", headers=BEARER, json={"score": 7.5})
            assert resp.status == 405
            # Feedback rides an input send, one point at a time.
            await mgr.get("rated").wait_for("idle", timeout=10.0, threshold=0.5)
            for kind, key, want in [("reward", "user_reward", 1), ("penalty", "user_penalty", 1)]:
                resp = await client.post("/api/sessions/rated/keys", headers=BEARER, json={
                    "keys": ["note", "Enter"], "force": True, "feedback": kind,
                })
                doc = await resp.json()
                assert resp.status == 200, doc
                assert doc["score_goal"][kind] == want
                assert getattr(mgr.get("rated").sdef, key) == want
            mgr.flush_persist()  # the registry write runs off the loop
            saved = next(row["def"] for row in mgr._store.load_all() if row["def"]["name"] == "rated")
            restored = SessionDef.from_dict(saved)
            assert restored.user_reward == 1 and restored.user_penalty == 1
            assert restored.score_goal
            resp = await client.post("/api/sessions/rated/children", headers=BEARER, json={
                "name": "off", "score_goal": False, "mesh": "-", "workflow": "-", "beads": False,
            })
            doc = await resp.json()
            assert resp.status == 201, doc
            assert not mgr.get("off").sdef.score_goal
            # Opted out: the opening is the parent block alone, no goal head.
            assert openings[1].startswith("---\n# claunch: the session that created you")
            resp = await client.post("/api/sessions/off/keys", headers=BEARER, json={
                "keys": ["note", "Enter"], "force": True, "feedback": "reward",
            })
            assert resp.status == 409
            resp = await client.post("/api/sessions/rated/children", headers=BEARER, json={
                "name": "child", "mesh": "-", "workflow": "-", "beads": False,
            })
            assert resp.status == 201, await resp.json()
            # A child never inherits the parent's counts, and its own goal
            # heads its own opening, ahead of the parent block.
            assert mgr.get("child").sdef.user_reward == 0
            assert mgr.get("child").sdef.user_penalty == 0
            assert openings[2].startswith(score_goal.prompt(mgr.get("child").sdef))
            assert "parent: rated" in openings[2]
            await client.put("/api/score-goal/defaults", headers=BEARER, json={"enabled": False})
            assert mgr.get("rated").sdef.score_goal
            resp = await client.get("/api/sessions?view=rail", headers=BEARER)
            assert resp.status == 200
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


async def _serve(mgr, mm):
    from aiohttp.test_utils import TestClient, TestServer

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def _wait_for(cond, what: str, timeout: float = 15.0) -> None:
    """Poll ``cond`` until it holds. A kill is a signal, not a state change:
    the process is gone when it is gone, so the assertions after one have to
    wait for it rather than read the tick they were written on."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")



def _declare_review_workflow(cwd) -> None:
    """A one-step workflow declared in ``cwd``, so preflight can find it."""
    d = cwd / ".claunch" / "workflows"
    d.mkdir(parents=True, exist_ok=True)
    (d / "review.yaml").write_text(
        "name: review\n"
        "start: look\n"
        "steps:\n"
        "  look:\n"
        "    title: Look\n"
        "    instructions: look at it\n",
        encoding="utf-8",
    )


def test_spawn_creates_a_child_that_inherits_and_joins(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(
                SessionDef(name="lead", harness="py", cwd=str(tmp_path), args=["-x"])
            )
            await mm.join("team", "lead", handle="lead")

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "mesh": "team", "role": "worker"},
                headers=BEARER,
            )
            assert resp.status == 201
            body = await resp.json()

            # the child is a copy of its parent, and knows whose it is
            child = body["session"]
            assert child["name"] == "w1"
            assert child["harness"] == "py"
            assert child["cwd"] == str(tmp_path)
            assert child["args"] == ["-x"]
            assert child["parent"] == "lead"
            # restored like its parent: a child outlives the daemon process,
            # because the state keyed by its name does (see stage_child())
            assert child["restore"] is True

            # ... and it is in the mesh, reaching its parent only
            assert body["mesh"]["ok"] is True
            assert body["mesh"]["handle"] == "w1"
            assert body["mesh"]["connected_to"] == ["lead"]
            assert mm.get("team").neighbours("w1") == ["lead"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_child_lands_in_its_parents_mesh_without_being_told(home, tmp_path):
    """The default that makes a spawn a pair.

    Naming no mesh used to make a child nobody could speak to — the failure
    this repo actually hit: a session created, briefed with its workflow, and
    left with nowhere to send the result.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="boss")

            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201
            body = await resp.json()
            assert body["mesh"]["ok"] is True
            assert body["mesh"]["mesh"] == "team"
            # ...connected to the parent under the handle the parent actually
            # holds, which is not its session name here
            assert body["mesh"]["connected_to"] == ["boss"]
            assert mm.get("team").neighbours("w1") == ["boss"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_parent_in_no_mesh_gets_one_opened_for_the_pair(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            assert mm.list() == []

            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201
            body = await resp.json()
            # named after the parent, holding exactly the two of them
            assert body["mesh"]["mesh"] == "lead"
            assert sorted(mm.get("lead").members) == ["lead", "w1"]
            assert mm.get("lead").connected("lead", "w1") is True

            # ...and the next spawn finds that one mesh and joins it, rather
            # than opening a second: the subtree stays in one room
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w2"}, headers=BEARER
            )
            assert resp.status == 201
            assert (await resp.json())["mesh"]["mesh"] == "lead"
            assert [m.name for m in mm.list()] == ["lead"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_children_answer_names_the_live_descendants(home, tmp_path):
    """claunch-trh9f.14: the MCP brief answer drops the descendants list but
    keeps live ones by name, so the daemon answer carries them apart."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            for child, parent in (("w1", "lead"), ("w1-r", "w1")):
                resp = await client.post(
                    f"/api/sessions/{parent}/children", json={"name": child},
                    headers=BEARER,
                )
                assert resp.status == 201
            body = await (await client.get("/api/sessions/lead/children", headers=BEARER)).json()
            assert body["descendants"] == ["w1", "w1-r"]
            assert body["live_descendants"] == ["w1", "w1-r"]
            # A held descendant has no process but its run is live: it stays
            # listed, as a held direct child counts as live. An exited one
            # that is not held drops out.
            mgr.get("w1-r").exited = True
            mgr.get("w1-r").held_at = "2026-11-27T00:00:00+00:00"
            body = await (await client.get("/api/sessions/lead/children", headers=BEARER)).json()
            assert body["live_descendants"] == ["w1", "w1-r"]
            mgr.get("w1-r").held_at = None
            body = await (await client.get("/api/sessions/lead/children", headers=BEARER)).json()
            assert body["live_descendants"] == ["w1"]
            mgr.get("w1-r").exited = False
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def _increasing_joined_at(monkeypatch):
    """Stamp each join a second later than the one before it.

    ``joined_at`` has seconds resolution, so two joins in one test would tie
    and the answer would fall to the mesh-name tie-break instead of the rule
    under test."""
    import itertools
    from datetime import datetime, timedelta, timezone
    from claude_launcher.daemon import mesh as mesh_mod

    ticks = itertools.count()
    start = datetime(2026, 10, 27, 10, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        mesh_mod, "utcnow",
        lambda: (start + timedelta(seconds=next(ticks))).isoformat())


def test_a_parent_in_several_meshes_gives_the_child_its_main_mesh(home, tmp_path, monkeypatch):
    """The first mesh the parent joined is its main one, and the child takes
    it (claunch-k3acp). This used to be a 400: refusing made every spawn from
    a session that had opened a second mesh of its own fail, and the cflow2
    delegation above it fall back to a sub-agent (claunch-ull6m). The rule is
    read off ``joined_at`` — recorded at the member's creation, so it is a
    fact to read rather than a guess to make.

    The real clock has seconds resolution, so the two joins below are stamped
    apart on purpose: otherwise the name decides, and this test would be
    about the tie-break."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            for name in ("alpha", "beta"):
                mm.create(name)
            _increasing_joined_at(monkeypatch)
            await mm.join("alpha", "lead", handle="lead")
            await mm.join("beta", "lead", handle="lead")

            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201, await resp.json()
            assert (await resp.json())["mesh"]["mesh"] == "alpha"

            # naming one still settles it outright
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w2", "mesh": "beta"},
                headers=BEARER,
            )
            assert resp.status == 201
            assert (await resp.json())["mesh"]["mesh"] == "beta"

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_child_can_skip_the_team_but_keeps_a_parent_channel(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "mesh": "-"},
                headers=BEARER,
            )
            assert resp.status == 201
            body = await resp.json()
            assert "mesh" not in body
            assert list(mm.get("team").members) == ["lead"]
            channel = body["parent_channel"]
            assert channel["created"] is True
            assert set(mm.get(channel["mesh"]).members) == {"lead", "w1"}
            assert mm.get(channel["mesh"]).connected("lead", "w1")
            # still a child, though: lineage is not a mesh property
            assert body["session"]["parent"] == "lead"

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_siblings_reach_each_other_until_their_parent_cuts_them(home, tmp_path):
    """Two workers spawned by one lead are siblings, which the default link
    strategy connects. The lead may cut and restore the pair (it spawned
    both); a worker may not."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")
            for name in ("w1", "w2"):
                resp = await client.post(
                    "/api/sessions/lead/children",
                    json={"name": name, "mesh": "team"},
                    headers=BEARER,
                )
                assert resp.status == 201

            mesh = mm.get("team")
            assert mesh.connected("w1", "w2") is True
            assert mesh.neighbours("lead") == ["w1", "w2"]

            # the lead cuts them apart and back — it spawned both, so it may
            resp = await client.patch(
                "/api/mesh/team/members/w1/links/w2",
                json={"enabled": False, "actor": "lead"},
                headers=BEARER,
            )
            assert resp.status == 200
            assert mesh.connected("w1", "w2") is False
            resp = await client.patch(
                "/api/mesh/team/members/w1/links/w2",
                json={"enabled": True, "actor": "lead"},
                headers=BEARER,
            )
            assert resp.status == 200
            assert mesh.connected("w1", "w2") is True

            # a worker may not undo it: it spawned nothing
            resp = await client.patch(
                "/api/mesh/team/members/w1/links/w2",
                json={"enabled": False, "actor": "w1"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert mesh.connected("w1", "w2") is True

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_connect_lets_a_child_reach_a_named_peer_from_the_start(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")
            mgr.create(SessionDef(name="qa", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "qa", handle="qa")

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "mesh": "team", "connect": ["qa"]},
                headers=BEARER,
            )
            assert resp.status == 201
            body = await resp.json()
            assert body["mesh"]["connected_to"] == ["lead", "qa"]
            assert mm.get("team").neighbours("w1") == ["lead", "qa"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_policy_refuses_with_403_not_400(home, tmp_path):
    """A refused spawn is well-formed, so it is not a bad request — the
    distinction is what tells an agent to stop retrying and ask a human.

    Provoked with ``over_limit: false``, because the child cap on its own no
    longer refuses: it warns and lets the spawn through. Asking to be held to
    it is what still produces the 403 this is about.
    """
    _register_py_harness()
    store.update(lambda doc: doc.update({"spawn": {"max_children": 1}}))

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w2", "over_limit": False}, headers=BEARER,
            )
            assert resp.status == 403
            assert "max_children" in (await resp.json())["error"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_child_cap_spawns_anyway_without_a_warning(home, tmp_path):
    """The default at the cap: a 201 with the child in it, and no warning.

    This is the whole point of the soft cap. A leader standing at 4/4 with a
    P0 to hand out gets the fifth worker on the same call it asked for it,
    instead of a 403 that costs it a turn to read and answer.
    """
    _register_py_harness()
    store.update(lambda doc: doc.update({"spawn": {"max_children": 1}}))

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201
            assert "warnings" not in await resp.json()   # a slot was free

            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w2"}, headers=BEARER
            )
            assert resp.status == 201
            body = await resp.json()
            assert body["session"]["name"] == "w2"
            assert "warnings" not in body   # the cap is crossed silently

            # And the child is really there, holding a slot of its own.
            assert sorted(mgr.live_children("lead")) == ["w1", "w2"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_ending_a_child_at_the_cap_makes_room_for_the_next(home, tmp_path):
    """What the refusal above tells the agent to do, actually working.

    The message says to end one first, so ending one has to be enough — with
    the exited record counted the agent would follow that advice, be refused
    again, and have no way left to tell a full daemon from a stuck one.
    """
    _register_py_harness()
    store.update(lambda doc: doc.update({"spawn": {"max_children": 1}}))

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201

            resp = await _approved_child_kill(client, "lead", "w1")
            assert resp.status == 200
            await _wait_for(lambda: mgr.get("w1").exited, "w1 to exit")

            # the replacement the refusal invited — one call, not two
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w2"}, headers=BEARER
            )
            assert resp.status == 201
            # and w1's record is still there to respawn from
            assert mgr.children("lead") == ["w1", "w2"]
            assert mgr.live_children("lead") == ["w2"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_children_reports_the_subtree_and_the_remaining_budget(home, tmp_path):
    _register_py_harness()
    store.update(lambda doc: doc.update({"spawn": {"max_children": 3}}))

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            await client.post(
                "/api/sessions/w1/children", json={"name": "w1a"}, headers=BEARER
            )

            resp = await client.get("/api/sessions/lead/children", headers=BEARER)
            assert resp.status == 200
            body = await resp.json()
            assert [c["name"] for c in body["children"]] == ["w1"]
            assert body["descendants"] == ["w1", "w1a"]  # the whole subtree
            assert body["children_remaining"] == 2
            assert body["can_spawn"] is True

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_child_runs_in_the_workspace_it_was_given(home, tmp_path):
    """The end the feature exists for: an agent names a workspace and the
    child's PTY actually starts there, without a path ever being typed."""
    _register_py_harness()
    elsewhere = tmp_path / "hq"
    elsewhere.mkdir()
    workspaces.add(str(elsewhere), name="hq")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "workspace": "hq"},
                headers=BEARER,
            )
            assert resp.status == 201
            assert (await resp.json())["session"]["cwd"] == str(elsewhere.resolve())

            # the parent stayed where it was — a child moves, not the tree
            assert mgr.get("lead").sdef.cwd == str(tmp_path)

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_children_lists_the_workspaces_a_child_may_be_sent_to(home, tmp_path):
    """An agent cannot read ~/.claude-launcher/.claunch.yaml's registry, so the budget report
    is where the names come from — otherwise 'workspace' is a field it can
    only guess at."""
    _register_py_harness()
    elsewhere = tmp_path / "hq"
    elsewhere.mkdir()
    workspaces.add(str(elsewhere), name="hq")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))

            resp = await client.get("/api/sessions/lead/children", headers=BEARER)
            body = await resp.json()
            assert "workspace" in body["may_choose"]
            assert [w["name"] for w in body["workspaces"]] == ["hq"]

            store.update(
                lambda doc: doc.update({"spawn": {"allow_workspace": False}})
            )
            resp = await client.get("/api/sessions/lead/children", headers=BEARER)
            body = await resp.json()
            assert "workspaces" not in body  # locked: no list, no field

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_unregistered_workspace_is_refused_with_403(home, tmp_path):
    _register_py_harness()
    store.update(lambda doc: doc.update({"spawn": {"allow_workspace": True}}))

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "workspace": "nowhere"},
                headers=BEARER,
            )
            assert resp.status == 403
            assert "no workspace named" in (await resp.json())["error"]
            # refused before anything was built: no half-made session left
            assert mgr.children("lead") == []

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_borrow_is_refused_by_the_stock_policy_with_403(home, tmp_path):
    """The policy (403, ask for the unlock) speaks before the definition
    layer (400, wrong harness) ever sees the request."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "borrow": "lender"},
                headers=BEARER,
            )
            assert resp.status == 403
            assert "spawn.allow_profile" in (await resp.json())["error"]
            assert mgr.children("lead") == []

            # null_token passes the policy (never gated) and is then refused
            # by the definition layer: a py harness has no token machinery.
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w2", "null_token": True},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "claude harness" in (await resp.json())["error"]
            assert mgr.children("lead") == []

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_exited_parent_cannot_spawn(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            mgr.kill("lead", force=True)
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 400
            assert "exited" in (await resp.json())["error"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_spawn_role_becomes_the_members_role_in_the_mesh(home, tmp_path):
    """One role reaches the membership and common opening for any harness."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")

            resp = await client.post(
                "/api/sessions/lead/children",
                # 'qa1' would infer reviewer anyway; the dropped handle 'w'
                # would hint worker. Naming the role explicitly is under test.
                json={"name": "qa1", "mesh": "team", "handle": "w",
                      "role": "reviewer"},
                headers=BEARER,
            )
            assert resp.status == 201
            body = await resp.json()
            assert body["mesh"]["role"] == "reviewer"
            assert "w" not in mm.get("team").members   # claunch-exo1o
            assert mm.get("team").members["qa1"].role == "reviewer"
            # ...and the py harness takes no stance, without failing the spawn
            assert body["session"]["role"] is None

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# onboarding: a session created with a job, not just a program
#
# The composition (create -> join -> start run -> brief) has always existed on
# the spawn endpoint. These cover it on the human path, and cover the two
# properties that made it worth lifting out: nothing is built until the
# request is known to be honourable, and the briefing arrives as ONE block.
# --------------------------------------------------------------------------- #
def test_create_joins_a_mesh_and_starts_a_run_in_one_call(home, tmp_path):
    # the opening is long and the child answers each of its lines: with the
    # terminal's echo on too, the two copies interleave and the stance line
    # can come out split (tests/_tty_echo.py, claunch-fepnp)
    _register_py_harness(NO_TTY_ECHO + CHILD)
    _declare_review_workflow(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            resp = await client.post(
                "/api/sessions",
                json={
                    "name": "w1", "profile": "py", "cwd": str(tmp_path),
                    "mesh": "team", "handle": "worker_1", "role": "worker",
                    "workflow": "review", "task": "take the API",
                },
                headers=BEARER,
            )
            assert resp.status == 201
            body = await resp.json()

            # the session's own fields stay at the top level, as they always
            # have, with each onboarding leg reported beside them
            assert body["name"] == "w1"
            assert body["mesh"]["ok"] is True
            assert body["mesh"]["handle"] == "w1"  # claunch-exo1o: the sent handle is dropped
            assert body["mesh"]["role"] == "worker"
            assert body["workflow"]["ok"] is True, body["workflow"]
            assert body["workflow"]["scope"] == "w1"
            assert body["task"]["ok"] is True
            assert mm.get("team").members["w1"].session == "w1"
            assert mgr.get("w1").sdef.role is None
            # history holds only the lines that scrolled off; the one copy
            # left may still be on the visible grid
            session = mgr.get("w1")
            await _wait_for(
                lambda: "stance (worker), binding [text id:" in
                "\n".join(session.capture(history=True) + session.capture()),
                "the harness-neutral role stance opening",
            )

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_unknown_mesh_is_refused_before_anything_is_built(home, tmp_path):
    """The reason preflight exists: the system prompt is fixed when the PTY
    starts, so the mesh has to be known first — which also turns 'the session
    came up, then the join failed' into a 400 with nothing left behind."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "w1", "profile": "py", "cwd": str(tmp_path),
                      "mesh": "nope"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "no mesh named" in (await resp.json())["error"]
            assert [s.sdef.name for s in mgr.list()] == []

            resp = await client.post(
                "/api/sessions",
                json={"name": "w1", "profile": "py", "cwd": str(tmp_path),
                      "workflow": "ghost"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "no workflow named" in (await resp.json())["error"]
            assert [s.sdef.name for s in mgr.list()] == []

            resp = await client.post(
                "/api/sessions",
                json={"name": "w1", "profile": "py", "cwd": str(tmp_path),
                      "role": "worker"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "only mean something with a 'mesh'" in (
                await resp.json()
            )["error"]
            assert [s.sdef.name for s in mgr.list()] == []

            mm.create("team")
            resp = await client.post(
                "/api/sessions",
                json={"name": "w1", "profile": "py", "cwd": str(tmp_path),
                      "mesh": "team", "role": "unknown-role"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "unknown role" in (await resp.json())["error"]
            assert [s.sdef.name for s in mgr.list()] == []

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_taken_handle_is_refused_before_the_session_exists(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            # claunch-exo1o: a member recorded before the change holds a
            # handle that is not its session name. A new session named after
            # it is refused up front; the handle it sends is dropped.
            await mm.join("team", "lead", handle="w1")

            resp = await client.post(
                "/api/sessions",
                json={"name": "w1", "profile": "py", "cwd": str(tmp_path),
                      "mesh": "team", "handle": "other"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "already taken" in (await resp.json())["error"]
            assert "w1" not in [s.sdef.name for s in mgr.list()]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_second_live_leader_fails_the_create_not_just_the_join(home, tmp_path):
    """An exclusive role already held live is refused at preflight — CLI and
    web both read this as a failed create (400, nothing built), instead of a
    session that came up outside its mesh with a join-failed footnote."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mgr.create(SessionDef(name="boss", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "boss", handle="lead1", role="leader")

            # A handle's spelling never makes a leader (claunch-noib2), so a
            # create whose handle reads "mod2"/"lead-b" asks for no exclusive
            # role; the refusal is exercised through an explicit role on the
            # spawn leg below. (An explicit `role:` on create is
            # claude-harness-only.)

            # The same refusal guards spawn — the shared onboarding path —
            # where an explicit mesh role is allowed for any harness.
            resp = await client.post(
                "/api/sessions/boss/children",
                json={"mesh": "team", "role": "leader"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "exclusive" in (await resp.json())["error"]
            assert [s.sdef.name for s in mgr.list()] == ["boss"]

            # A non-exclusive role sails through the same door.
            resp = await client.post(
                "/api/sessions",
                json={"name": "w1", "profile": "py", "cwd": str(tmp_path),
                      "mesh": "team", "handle": "w1"},
                headers=BEARER,
            )
            assert resp.status == 201

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_identity_goes_to_the_system_prompt_but_the_roster_never_does(home, tmp_path):
    """The split the two channels are for: a handle holds for the session's
    life and belongs in the prompt; who it can reach is rewired mid-session
    and must stay in the briefing, which is re-derived every time."""
    from claude_launcher.daemon import onboard

    _declare_review_workflow(tmp_path)
    plan = onboard.preflight(
        {"mesh": "team", "handle": "worker_1", "workflow": "review"},
        mesh_mgr=_FakeMeshMgr(),
        session_name="w1",
        cwd=str(tmp_path),
        harness="claude",
    )
    assert "handle 'w1'" in plan.identity  # claunch-exo1o
    assert "review" in plan.identity
    # never the roster: it goes stale the moment connect/disconnect runs
    assert "members:" not in plan.identity
    assert "reach" in plan.identity  # ...it points at the briefing instead

    # and nothing at all for a harness with no system prompt to append to
    bare = onboard.preflight(
        {"mesh": "team", "handle": "worker_1"},
        mesh_mgr=_FakeMeshMgr(), session_name="w1",
        cwd=str(tmp_path), harness="py",
    )
    assert bare.identity == ""


def test_a_child_is_told_who_is_waiting_on_it(home, tmp_path):
    """Both channels, because they answer different questions.

    The system prompt survives a compaction, so it is where "whose work is
    this" belongs. The opening block is what is on screen during the first
    turn — the turn where a child decides whether reporting back is part of
    the job — so it carries the same fact and the command that acts on it.
    """
    from claude_launcher.daemon import onboard

    plan = onboard.preflight(
        {"mesh": "team", "handle": "w1"},
        mesh_mgr=_FakeMeshMgr(),
        session_name="w1",
        cwd=str(tmp_path),
        harness="claude",
        parent="lead",
    )
    assert "'lead'" in plan.identity
    # the handle the parent actually holds, not its session name
    assert plan.parent_handle == "boss"
    assert "'boss'" in plan.identity

    block = onboard._parent_block(plan)
    assert "parent: lead" in block
    assert 'claunch mesh send team boss "..."' in block


def test_a_child_with_no_channel_back_is_told_that_too(home, tmp_path):
    """The silent failure this feature exists to end. A child that cannot
    reach its parent must say so, not work on and finish into the void."""
    from claude_launcher.daemon import onboard

    plan = onboard.preflight(
        {}, mesh_mgr=_FakeMeshMgr(), session_name="w1",
        cwd=str(tmp_path), harness="claude", parent="lead",
    )
    assert "parent channel" in plan.identity
    assert "no shared mesh" in onboard._parent_block(plan)


def test_the_opening_block_leads_with_the_parent(home, tmp_path):
    """Ordering, not just presence: an assignment read before its author is
    an assignment whose result has nowhere to go."""
    _register_py_harness()
    _declare_review_workflow(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        seen: dict = {}
        real_build = harness_mod.build_command

        def spy(sdef, **kw):
            if sdef.name == "w1":
                seen["opening"] = kw.get("opening", "")
            return real_build(sdef, **kw)

        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")
            harness_mod.build_command = spy
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "workflow": "review", "task": "take the API"},
                headers=BEARER,
            )
            assert resp.status == 201
        finally:
            harness_mod.build_command = real_build
            await mgr.shutdown_all()
            await client.close()

        opening = seen["opening"]
        assert opening.startswith("---\n# claunch: the session that created you")
        assert "parent: lead" in opening
        # ...ahead of the mesh briefing, the run assignment and the task
        assert opening.index("parent: lead") < opening.index("workflow: review")
        assert opening.endswith("take the API")

    asyncio.run(run())


V2_ONE_TASK = (
    "cflow: 2\n"
    "name: look2\n"
    "description: one task\n"
    "nodes:\n"
    "  look: {prompt: look at it}\n"
    "body: look\n"
)


@pytest.mark.parametrize("version", [1, 2])
def test_the_opening_run_block_names_its_engine_and_tools(home, tmp_path, version):
    """claunch-9hq34: the block says which engine holds the run and which
    tools reach it, so an agent does not ask the other engine's status, hear
    "start one", and start a second run beside the one it was given."""
    _register_py_harness()
    if version == 1:
        _declare_review_workflow(tmp_path)
        workflow = "review"
    else:
        d = tmp_path / ".claunch" / "workflows" / "v2"
        d.mkdir(parents=True, exist_ok=True)
        (d / "look2.yaml").write_text(V2_ONE_TASK, encoding="utf-8")
        workflow = "look2"

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        seen: dict = {}
        real_build = harness_mod.build_command

        def spy(sdef, **kw):
            if sdef.name == "w1":
                seen["opening"] = kw.get("opening", "")
            return real_build(sdef, **kw)

        try:
            mm.create("team")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")
            harness_mod.build_command = spy
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "workflow": workflow, "task": "take the API"},
                headers=BEARER,
            )
            assert resp.status == 201, await resp.text()
        finally:
            harness_mod.build_command = real_build
            await mgr.shutdown_all()
            await client.close()
        return seen["opening"]

    opening = asyncio.run(run())
    if version == 1:
        assert "workflow: review (cflow v1)" in opening
        assert "the MCP tool named 'status', not flow_status" in opening
        assert "engine: cflow v1." in opening and "do not call flow_start" in opening
    else:
        assert "workflow: look2 (cflow v2)" in opening
        assert "engine: cflow v2." in opening and "do not call 'start'" in opening


class _FakeMeshMgr:
    """Just the lookups preflight makes — no daemon, no event loop."""

    class _Member:
        handle = "boss"

    class _Mesh:
        name = "team"
        members: dict = {}
        roleset = mesh_roles.resolve()

    def get(self, name):
        if name != "team":
            from claude_launcher.daemon.mesh import MeshError

            raise MeshError(f"no mesh named {name!r}")
        return self._Mesh()

    def exclusive_holder(self, mesh, handle, role, subroles=()):
        return None  # no live holder in the fake — preflight passes

    def list(self):
        return [self._Mesh()]

    def resolve_sender(self, name, sender):
        return self._Member() if name == "team" and sender == "lead" else None

    def member_for_session(self, mesh, session):
        return self.resolve_sender(mesh.name, session)


def test_the_join_and_the_run_happen_before_the_harness_starts(home, tmp_path):
    """The ordering the opening message depends on.

    A harness that takes its first message as an argument has to be handed one
    before it is spawned -- which means the mesh join and the cflow run, whose
    briefing and assignment make up that message, have to be done while the
    session exists but is not yet running. So by the time argv is built, both
    have already landed.
    """
    _register_py_harness()
    _declare_review_workflow(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        seen: dict = {}
        real_build = harness_mod.build_command

        def spy(sdef, **kw):
            seen["opening"] = kw.get("opening", "")
            seen["in_mesh"] = "w1" in mm.get("team").members
            seen["has_run"] = sdef.name in cflow_state.scopes_in(sdef.cwd)
            return real_build(sdef, **kw)

        try:
            mm.create("team")
            harness_mod.build_command = spy
            resp = await client.post(
                "/api/sessions",
                json={
                    "name": "w1", "profile": "py", "cwd": str(tmp_path),
                    "mesh": "team", "handle": "worker_1",
                    "workflow": "review", "task": "take the API",
                },
                headers=BEARER,
            )
            assert resp.status == 201
        finally:
            harness_mod.build_command = real_build
            await mgr.shutdown_all()
            await client.close()

        assert seen["in_mesh"] is True, "joined after the harness was spawned"
        assert seen["has_run"] is True, "run started after the harness was spawned"
        # ...and the whole assignment was composed and available as one message
        assert "w1" in seen["opening"]
        assert "review" in seen["opening"]
        assert seen["opening"].endswith("take the API")

    asyncio.run(run())


def test_a_session_that_fails_to_start_does_not_leave_its_mesh_seat_behind(
    home, tmp_path
):
    """Arranging before starting means there is something to undo.

    The name goes straight back into circulation when the create fails, so a
    membership left behind would not merely leak -- the next session to take
    the name would inherit it.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        real_build = harness_mod.build_command

        def boom(sdef, **kw):
            raise harness_mod.HarnessError("no such program")

        try:
            mm.create("team")
            harness_mod.build_command = boom
            resp = await client.post(
                "/api/sessions",
                json={
                    "name": "w1", "profile": "py", "cwd": str(tmp_path),
                    "mesh": "team", "handle": "worker_1",
                },
                headers=BEARER,
            )
            assert resp.status == 400
        finally:
            harness_mod.build_command = real_build

        try:
            assert "w1" not in mm.get("team").members
            # and the name is genuinely free again
            resp = await client.get("/api/sessions", headers=BEARER)
            assert [s["name"] for s in (await resp.json())["sessions"]] == []
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_an_agent_ends_the_child_it_spawned(home, tmp_path):
    """The counterpart of the POST: a slot given back by the one who took it.

    Without it a session could grow a team and never retire it — every child
    is a live terminal against the spawn budget, and the only way to end one
    was to ask a human.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            caps = await (await client.get(
                "/api/sessions/lead/children", headers=BEARER)).json()
            before = (caps["children_used"], caps["children_remaining"])
            assert before[0] == 0

            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201
            assert mgr.children("lead") == ["w1"]
            caps = await (await client.get(
                "/api/sessions/lead/children", headers=BEARER)).json()
            assert caps["children_used"] == 1

            resp = await _approved_child_kill(client, "lead", "w1")
            assert resp.status == 200
            assert (await resp.json())["request"]["target"] == "w1"
            await _wait_for(lambda: mgr.get("w1").exited, "w1 to exit")

            # the mesh row stays, saying what it is rather than vanishing:
            # the child is respawnable until somebody clears it, and a roster
            # that forgot it would forget the work it was doing
            mesh = mm.get(mm.list()[0].name)
            assert "w1" in mesh.members
            last = mm.mesh_info(mesh, state="all")["members"][-1]
            assert last["reachability"] == "exited"

            # and the slot came back on THAT call, not on a second one. The
            # first cut of this counted exited children against the cap, so
            # `kill` freed the terminal and kept the budget — which reads as
            # working right up until someone tries to spawn a replacement.
            caps = await (await client.get(
                "/api/sessions/lead/children", headers=BEARER)).json()
            assert (caps["children_used"], caps["children_remaining"]) == before
            assert caps["can_spawn"] is True
            # the child list still shows it: the record is what respawn needs
            assert [c["name"] for c in caps["children"]] == ["w1"]

            # calling again changes nothing, and says so. This used to drop
            # the record, which put the destructive step exactly where a
            # caller reaches when the first call looked like it had not
            # worked — and the first real use did look like that, because of
            # the budget bug asserted just above. The retry deleted a record
            # that was supposed to stay respawnable, and stranded the mesh
            # row naming it. A retry an agent can be induced into must be safe.
            resp = await client.post(
                "/api/sessions/lead/children/w1/kill", headers=BEARER
            )
            assert resp.status == 200
            assert (await resp.json())["already_exited"] is True
            resp = await client.get("/api/sessions", headers=BEARER)
            names = [s["name"] for s in (await resp.json())["sessions"]]
            assert names == ["lead", "w1"]
            assert "w1" in mm.get(mm.list()[0].name).members
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_session_may_not_end_a_peer_or_itself(home, tmp_path):
    """Authority runs down the tree only.

    Two workers spawned by one lead are peers, and a peer that can end its
    peer turns a coordination bug into a lost session. Ending yourself is
    refused for a plainer reason: the caller would be answering from a
    terminal it had just closed. Both are the operator's to do.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            for child in ("w1", "w2"):
                resp = await client.post(
                    "/api/sessions/lead/children",
                    json={"name": child},
                    headers=BEARER,
                )
                assert resp.status == 201

            # sibling: refused
            resp = await client.post(
                "/api/sessions/w1/children/w2/kill", headers=BEARER
            )
            assert resp.status == 403
            assert "not a peer" in (await resp.json())["error"]

            # upwards: refused (a child does not retire its parent)
            resp = await client.post(
                "/api/sessions/w1/children/lead/kill", headers=BEARER
            )
            assert resp.status == 403

            # itself: refused
            resp = await client.post(
                "/api/sessions/w1/children/w1/kill", headers=BEARER
            )
            assert resp.status == 400
            assert "cannot end itself" in (await resp.json())["error"]

            # nobody died
            assert not mgr.get("w1").exited and not mgr.get("w2").exited
            assert not mgr.get("lead").exited
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_grandchild_is_reachable_but_a_stranger_is_not(home, tmp_path):
    """``commands`` is the whole subtree, not just direct children — a lead
    retires a team its worker built. A session outside the subtree is not
    reachable at all, spawned by nobody in it."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            mgr.create(SessionDef(name="rogue", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201
            resp = await client.post(
                "/api/sessions/w1/children", json={"name": "gc"}, headers=BEARER
            )
            assert resp.status == 201

            # a root session it never spawned
            resp = await client.post(
                "/api/sessions/lead/children/rogue/kill", headers=BEARER
            )
            assert resp.status == 403
            assert not mgr.get("rogue").exited

            # its worker's worker
            resp = await _approved_child_kill(client, "lead", "gc")
            assert resp.status == 200
            await _wait_for(lambda: mgr.get("gc").exited, "gc to exit")
            assert not mgr.get("w1").exited
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_record_a_mesh_still_names_is_not_dropped(home, tmp_path):
    """The row and the record are one fact kept in two files.

    Dropping the record alone leaves a member that reads ``missing``, cannot
    be respawned (respawn reads the record that was just deleted) and — since
    a member's lineage is derived from the live session tree rather than
    stored — loses the spawn edge saying who it worked for, so the topology
    redraws itself with the child promoted to a root. Nothing in the mesh can
    undo that; only an operator's ``×``. This is the state that actually
    happened once, and the guard that makes it unreachable.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children", json={"name": "w1"}, headers=BEARER
            )
            assert resp.status == 201
            name = mm.list()[0].name
            assert "w1" in mm.get(name).members

            # end it: allowed, and the row is *meant* to outlive the terminal
            resp = await client.post("/api/sessions/w1/kill", headers=BEARER)
            assert resp.status == 200
            await _wait_for(lambda: mgr.get("w1").exited, "w1 to exit")
            assert "w1" in mm.get(name).members

            # forget it: refused while the roster still names it
            resp = await client.delete("/api/sessions/w1", headers=BEARER)
            assert resp.status == 409
            error = (await resp.json())["error"]
            assert "still a mesh member" in error and name in error
            assert "w1" in [s.sdef.name for s in mgr.list()]
            # and the lineage the topology draws is intact
            assert mgr.ancestors("w1") == ["lead"]

            # the bulk call skips it rather than refusing outright, and says
            # which — an omission that looked like a no-op would read as the
            # clear not having taken
            mgr.create(SessionDef(name="loose", harness="py", cwd=str(tmp_path)))
            await client.post("/api/sessions/loose/kill", headers=BEARER)
            await _wait_for(lambda: mgr.get("loose").exited, "loose to exit")
            resp = await client.delete("/api/sessions", headers=BEARER)
            body = await resp.json()
            assert body["removed"] == ["loose"]
            assert [k["name"] for k in body["kept"]] == ["w1"]
            assert body["kept"][0]["meshes"][0]["mesh"] == name
            assert "w1" in [s.sdef.name for s in mgr.list()]

            # leaving the mesh releases it — the two steps in the order the
            # refusal asks for
            resp = await client.delete(
                f"/api/mesh/{name}/members/w1", headers=BEARER
            )
            assert resp.status == 200
            resp = await client.delete("/api/sessions/w1", headers=BEARER)
            assert resp.status == 200
            assert [s.sdef.name for s in mgr.list()] == ["lead"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_force_delete_releases_the_roster_and_the_record_together(home, tmp_path):
    """``?force=1`` is the guard resolved rather than bypassed: the held
    record is taken off its rosters first (the same leave as the roster's ×)
    and only then dropped, so the row and the record still go together —
    the invariant the 409 exists for, kept from the other side. Both the
    single delete and the bulk clear speak it."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            for child in ("w1", "w2"):
                resp = await client.post(
                    "/api/sessions/lead/children",
                    json={"name": child},
                    headers=BEARER,
                )
                assert resp.status == 201
                resp = await client.post(
                    f"/api/sessions/{child}/kill", headers=BEARER
                )
                assert resp.status == 200
                await _wait_for(
                    lambda c=child: mgr.get(c).exited, f"{child} to exit"
                )
            name = mm.list()[0].name
            assert {"w1", "w2"} <= set(mm.get(name).members)

            # the single delete: refused plain, released and dropped forced
            resp = await client.delete("/api/sessions/w1", headers=BEARER)
            assert resp.status == 409
            resp = await client.delete(
                "/api/sessions/w1?force=1", headers=BEARER
            )
            assert resp.status == 200
            assert "w1" not in mm.get(name).members
            assert "w1" not in [s.sdef.name for s in mgr.list()]

            # the bulk clear: kept plain (nothing else to remove), gone forced
            resp = await client.delete("/api/sessions", headers=BEARER)
            body = await resp.json()
            assert [k["name"] for k in body["kept"]] == ["w2"]
            resp = await client.delete("/api/sessions?force=1", headers=BEARER)
            body = await resp.json()
            assert body["removed"] == ["w2"] and body["kept"] == []
            assert "w2" not in mm.get(name).members
            assert [s.sdef.name for s in mgr.list()] == ["lead"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# a checkout of the child's own
# --------------------------------------------------------------------------- #
def _git(*args, cwd):
    import subprocess

    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )


def _build_repo(path):
    _git("init", "-q", cwd=path)
    _git("config", "user.email", "t@example.com", cwd=path)
    _git("config", "user.name", "t", cwd=path)
    (path / "a.txt").write_text("one\n", encoding="utf-8")
    _git("add", "-A", cwd=path)
    _git("commit", "-qm", "one", cwd=path)


def _repo(repo_template, path):
    """A one-commit repository for a parent session to be standing in."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return repo_template("spawn-api", _build_repo, path)


def test_a_child_runs_in_a_worktree_of_its_parents_repository(home, tmp_path, repo_template):
    """The thing a fleet needs and a shared checkout cannot give: two children
    of one parent editing the same repository without editing each other's
    files."""
    _register_py_harness()
    repo = _repo(repo_template, tmp_path / "repo")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(repo)))

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "worktree": "helper"},
                headers=BEARER,
            )
            assert resp.status == 201
            cwd = (await resp.json())["session"]["cwd"]
            # the name asked for, exactly: the auto rule below is a fallback,
            # not a rewrite, which is what makes naming an EXISTING one
            # return to it
            assert cwd == str(repo / ".claude" / "worktrees" / "helper")
            # a real worktree on a branch of its own, not just a directory
            assert (repo / ".claude" / "worktrees" / "helper" / "a.txt").exists()
            assert "helper" in _git("worktree", "list", cwd=repo).stdout

            # the parent stayed in the checkout it was launched in
            assert mgr.get("lead").sdef.cwd == str(repo)

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_worktree_is_cut_off_the_event_loop(home, tmp_path, repo_template, monkeypatch):
    """A child's worktree is several git calls; on 2026-11-20 they ran on the
    daemon's event loop and stalled every page for as long as git took. The
    spawn route cuts it on a worker thread."""
    import threading

    from claude_launcher import spawn as spawn_mod

    _register_py_harness()
    repo = _repo(repo_template, tmp_path / "repo")
    threads = []
    real = spawn_mod.make_worktree

    def spy(*a, **kw):
        threads.append(threading.current_thread() is threading.main_thread())
        return real(*a, **kw)

    monkeypatch.setattr(spawn_mod, "make_worktree", spy)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(repo)))
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "worktree": "helper"},
                headers=BEARER,
            )
            assert resp.status == 201, await resp.text()
            assert (repo / ".claude" / "worktrees" / "helper" / "a.txt").exists()
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())
    assert threads == [False]


def test_the_worktree_is_cut_from_the_workspace_a_child_was_sent_to(home, tmp_path, repo_template):
    """'A worktree of the workspace I sent it to' has to mean what it says, so
    the checkout is cut from whatever directory the other fields settled on."""
    _register_py_harness()
    elsewhere = _repo(repo_template, tmp_path / "hq")
    workspaces.add(str(elsewhere), name="hq")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "workspace": "hq", "worktree": "helper"},
                headers=BEARER,
            )
            assert resp.status == 201
            cwd = (await resp.json())["session"]["cwd"]
            assert cwd == str(elsewhere.resolve() / ".claude" / "worktrees" / "helper")

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_policy_can_keep_a_child_out_of_its_own_checkout(home, tmp_path, repo_template):
    _register_py_harness()
    repo = _repo(repo_template, tmp_path / "repo")
    store.update(lambda doc: doc.update({"spawn": {"allow_worktree": False}}))

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(repo)))

            report = await (
                await client.get("/api/sessions/lead/children", headers=BEARER)
            ).json()
            assert "worktree" not in report["may_choose"]

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "worktree": "helper"},
                headers=BEARER,
            )
            assert resp.status == 403
            assert "allow_worktree" in (await resp.json())["error"]
            assert "w1" not in [s.sdef.name for s in mgr.list()]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_by_default_a_child_may_cut_one(home, tmp_path, repo_template):
    """On by default, for the same reason allow_workspace is: the checkout is
    derived from the repository the parent is already in, not a path an agent
    named."""
    _register_py_harness()
    repo = _repo(repo_template, tmp_path / "repo")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(repo)))
            report = await (
                await client.get("/api/sessions/lead/children", headers=BEARER)
            ).json()
            assert "worktree" in report["may_choose"]

            # `false` and `"true"` are not the names of worktrees. `False`
            # used to cut a checkout called `False`, and the string "true" one
            # called `true` that every later child re-entered (claunch-ouvjx).
            # Every spelling of a boolean, and "", is refused with the right
            # values named, and nothing is created.
            for bad in (False, True, "true", "True", "false", ""):
                resp = await client.post(
                    "/api/sessions/lead/children",
                    json={"name": "w1", "worktree": bad},
                    headers=BEARER,
                )
                assert resp.status == 400, bad
                error = (await resp.json())["error"]
                assert "'auto'" in error and "'none'" in error, error
                assert "w1" not in [s.sdef.name for s in mgr.list()]
            branches = _git("branch", cwd=repo).stdout.lower()
            assert "true" not in branches and "false" not in branches
            assert not (repo / ".claude" / "worktrees" / "true").exists()

            # `none` is no checkout of its own: the parent's directory.
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "worktree": "none"},
                headers=BEARER,
            )
            assert resp.status == 201
            assert (await resp.json())["session"]["cwd"] == str(repo)
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_reused_child_worktree_is_brought_up_to_date_or_the_spawn_is_refused(
    home, tmp_path, repo_template
):
    """A reused checkout is rebased first; when that cannot be done nothing
    is created -- a child that woke up in a conflicted checkout would spend
    its first turn on a mess it did not make."""
    _register_py_harness()
    repo = _repo(repo_template, tmp_path / "repo")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(repo)))
            base = (
                _git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo).stdout.strip()
            )

            first = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "worktree": "helper"},
                headers=BEARER,
            )
            assert first.status == 201
            # the parent's branch moves on while the child works
            (repo / "moved-on.txt").write_text("later\n", encoding="utf-8")
            _git("add", "-A", cwd=repo)
            _git("commit", "-qm", "later", cwd=repo)

            second = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w2", "worktree": "helper", "rebase_onto": base},
                headers=BEARER,
            )
            assert second.status == 201
            cwd = (await second.json())["session"]["cwd"]
            assert (Path(cwd) / "moved-on.txt").exists()

            # now the two sides disagree on a file: the rebase is aborted
            tree = repo / ".claude" / "worktrees" / "helper"
            (tree / "a.txt").write_text("theirs\n", encoding="utf-8")
            _git("add", "-A", cwd=tree)
            _git("commit", "-qm", "theirs", cwd=tree)
            (repo / "a.txt").write_text("ours\n", encoding="utf-8")
            _git("add", "-A", cwd=repo)
            _git("commit", "-qm", "ours", cwd=repo)

            third = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w3", "worktree": "helper", "rebase_onto": base},
                headers=BEARER,
            )
            assert third.status == 400
            assert "aborted" in (await third.json())["error"]
            assert "w3" not in [s.sdef.name for s in mgr.list()]
            # and the checkout is as it was left, not mid-rebase
            assert (tree / "a.txt").read_text(encoding="utf-8") == "theirs\n"

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_child_worktree_can_branch_from_another_worktree(
    home, tmp_path, repo_template
):
    """``branch_from`` starts a NEW child checkout on another worktree's
    branch; it is refused for a checkout that already exists and beside
    ``rebase_onto``, and a refusal creates no session."""
    _register_py_harness()
    repo = _repo(repo_template, tmp_path / "repo")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(repo)))
            first = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "worktree": "helper"},
                headers=BEARER,
            )
            assert first.status == 201
            tree = repo / ".claude" / "worktrees" / "helper"
            (tree / "helper-only.txt").write_text("x\n", encoding="utf-8")
            _git("add", "-A", cwd=tree)
            _git("commit", "-qm", "helper", cwd=tree)

            second = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w2", "worktree": "next", "branch_from": "helper"},
                headers=BEARER,
            )
            assert second.status == 201, await second.text()
            cwd = Path((await second.json())["session"]["cwd"])
            assert (cwd / "helper-only.txt").exists()
            assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd).stdout.strip() == "next"

            for body, words in (
                ({"name": "w3", "worktree": "helper", "branch_from": "next"},
                 "already exists"),
                ({"name": "w3", "worktree": "fresh", "branch_from": "helper",
                  "rebase_onto": "helper"}, "both given"),
            ):
                resp = await client.post(
                    "/api/sessions/lead/children", json=body, headers=BEARER)
                assert resp.status == 400
                assert words in (await resp.json())["error"]
            assert "w3" not in [s.sdef.name for s in mgr.list()]
            assert not (repo / ".claude" / "worktrees" / "fresh").exists()
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_worktree_of_a_directory_that_is_no_repository_is_refused(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "worktree": "helper"},
                headers=BEARER,
            )
            assert resp.status == 400
            assert "not inside a git repository" in (await resp.json())["error"]
            assert "w1" not in [s.sdef.name for s in mgr.list()]
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the pair: which run a child drives is the parent's workflow's to declare
# --------------------------------------------------------------------------- #
def _declare_paired_workflows(cwd) -> None:
    """Two workflows that are two halves of one procedure.

    ``lead-flow`` pairs its children with ``worker-flow``; ``review`` (from
    :func:`_declare_review_workflow`) pairs with nothing, which is the other
    answer this feature has to be able to give.
    """
    d = cwd / ".claunch" / "workflows"
    d.mkdir(parents=True, exist_ok=True)
    (d / "lead-flow.yaml").write_text(
        "name: lead-flow\n"
        "start: watch\n"
        "default_child_cflow: worker-flow\n"
        "steps:\n"
        "  watch:\n"
        "    title: Watch\n"
        "    instructions: watch the fleet\n",
        encoding="utf-8",
    )
    (d / "worker-flow.yaml").write_text(
        "name: worker-flow\n"
        "start: work\n"
        "steps:\n"
        "  work:\n"
        "    title: Work\n"
        "    instructions: do the one thing\n",
        encoding="utf-8",
    )


def _lead_driving(mgr, tmp_path, workflow: str) -> None:
    """A parent session standing in ``tmp_path``, with a run of its own."""
    mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
    if workflow:
        cflow_engine.start(workflow, cwd=str(tmp_path), scope="lead")


def test_a_child_starts_on_the_run_its_parents_workflow_pairs_it_with(home, tmp_path):
    """The pair, end to end: the spawn names no workflow and the child gets
    one anyway - the one ``lead-flow`` declares, scoped to the child."""
    _register_py_harness()
    _declare_paired_workflows(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            _lead_driving(mgr, tmp_path, "lead-flow")
            await mm.join("team", "lead", handle="lead")

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "role": "worker"},
                headers=BEARER,
            )
            assert resp.status == 201
            body = await resp.json()
            assert body["workflow"]["ok"] is True, body["workflow"]
            assert body["workflow"]["workflow"] == "worker-flow"
            # the run is the CHILD's work, not the parent's: its own scope
            assert body["workflow"]["scope"] == "w1"
            assert "w1" in cflow_state.scopes_in(str(tmp_path))

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_parent_whose_workflow_pairs_with_nothing_gives_its_child_no_run(
    home, tmp_path
):
    """The other answer, and the point of the whole change: a parent driving
    a workflow that declares no pair hands its child NO run. Where the
    child's role used to decide, a worker-role child got the worker flow no
    matter what its parent was actually doing."""
    _register_py_harness()
    _declare_paired_workflows(tmp_path)
    _declare_review_workflow(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            _lead_driving(mgr, tmp_path, "review")   # declares no pair
            await mm.join("team", "lead", handle="lead")

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "role": "worker"},
                headers=BEARER,
            )
            assert resp.status == 201
            body = await resp.json()
            assert "workflow" not in body, body.get("workflow")
            assert "w1" not in cflow_state.scopes_in(str(tmp_path))

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_parent_driving_no_run_at_all_pairs_its_child_with_nothing(home, tmp_path):
    """Nothing to read the pair off is the same answer as a workflow that
    declares none - and never the directory's default-scope run, which
    belongs to whoever started it rather than to this parent."""
    _register_py_harness()
    _declare_paired_workflows(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            _lead_driving(mgr, tmp_path, "")                     # no run of its own
            cflow_engine.start("lead-flow", cwd=str(tmp_path))   # somebody else's
            await mm.join("team", "lead", handle="lead")

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "role": "worker"},
                headers=BEARER,
            )
            assert resp.status == 201
            assert "workflow" not in await resp.json()

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_named_workflow_overrides_the_pair_and_a_dash_refuses_it(home, tmp_path):
    """Two ways to differ from the pair, because they are different wishes:
    'this child runs something else' and 'this child runs nothing'."""
    _register_py_harness()
    _declare_paired_workflows(tmp_path)
    _declare_review_workflow(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            _lead_driving(mgr, tmp_path, "lead-flow")
            await mm.join("team", "lead", handle="lead")

            named = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "workflow": "review"},
                headers=BEARER,
            )
            assert named.status == 201
            assert (await named.json())["workflow"]["workflow"] == "review"

            refused = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w2", "workflow": "-"},
                headers=BEARER,
            )
            assert refused.status == 201
            body = await refused.json()
            assert "workflow" not in body, body.get("workflow")
            assert "w2" not in cflow_state.scopes_in(str(tmp_path))
            # the parent's choice for its child, not a user's refusal: nothing
            # is recorded for a leader to read (claunch-val3l)
            assert "cflow" not in body
            assert mgr.get("w2").sdef.cflow_declined is None

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_children_reports_the_run_the_next_child_would_start_on(home, tmp_path):
    """The pickers' single source: the spawn forms preselect this rather than
    computing the pair themselves, so what the form shows is what the spawn
    does."""
    _register_py_harness()
    _declare_paired_workflows(tmp_path)
    _declare_review_workflow(tmp_path)

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            _lead_driving(mgr, tmp_path, "lead-flow")
            mgr.create(SessionDef(name="solo", harness="py", cwd=str(tmp_path)))
            cflow_engine.start("review", cwd=str(tmp_path), scope="solo")

            paired = await client.get("/api/sessions/lead/children", headers=BEARER)
            assert (await paired.json())["child_cflow"] == "worker-flow"

            unpaired = await client.get("/api/sessions/solo/children", headers=BEARER)
            assert (await unpaired.json())["child_cflow"] == ""

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_unnamed_child_gets_a_worktree_named_after_both_sessions(home, tmp_path, repo_template):
    """The quick job's case, and the whole point of the naming rule.

    The dashboard's quick-job form types a task and nothing else -- no child
    name, no worktree name -- so the browser cannot finish the name: the
    child's `sN` is the daemon's to pick. It used to fall back to the PARENT's
    name, which is how a fleet of quick jobs leaves a repository full of
    `lead-<stamp>` checkouts that no longer say which worker each one is. So
    the request travels as `worktree: auto` and the daemon, which knows both
    session names by then, names it `<parent>-<child>-<stamp>`.
    """
    _register_py_harness()
    repo = _repo(repo_template, tmp_path / "repo")

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(repo)))

            resp = await client.post(
                "/api/sessions/lead/children",
                json={"worktree": "auto"},   # no name of its own, no name for it
                headers=BEARER,
            )
            assert resp.status == 201
            child = (await resp.json())["session"]
            kid = child["name"]
            assert kid != "lead"

            tree = Path(child["cwd"]).name
            assert tree.startswith(f"lead-{kid}-"), tree
            # A real checkout on a branch of the same name -- not just a
            # directory, and not a branch called `auto`.
            assert Path(child["cwd"], "a.txt").exists()
            assert tree in _git("worktree", "list", cwd=repo).stdout
            assert tree in _git("branch", "--list", tree, cwd=repo).stdout
            assert "auto" not in _git("branch", "--list", "auto", cwd=repo).stdout

            # Two of them, and they do not collide or share a checkout.
            resp2 = await client.post(
                "/api/sessions/lead/children",
                json={"worktree": "auto"},
                headers=BEARER,
            )
            assert resp2.status == 201
            sibling = (await resp2.json())["session"]
            assert sibling["cwd"] != child["cwd"]
            assert Path(sibling["cwd"]).name.startswith(f"lead-{sibling['name']}-")

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_child_named_after_a_leader_parent_does_not_inherit_the_leader_role(
    home, tmp_path
):
    """A child's auto name is the parent's plus a suffix (claunch-yz8ns), so its
    LEADING WORD is the parent's: ``lead-a`` reads as "a lead" to the handle
    inference and was refused as a second exclusive leader of the parent's own
    mesh. The name was the daemon's, not the caller's, so it must not claim a
    role — the second child of ``lead`` has to be created, not refused.

    A role the request DOES name still wins, and that is asserted beside it so
    the fix cannot be "ignore every role on a spawn".
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            names = []
            for _ in range(2):
                resp = await client.post(
                    "/api/sessions/lead/children",
                    json={"worktree": "none"},
                    headers=BEARER,
                )
                assert resp.status == 201, await resp.text()
                body = await resp.json()
                names.append(body["session"]["name"])
                assert body["mesh"]["role"] == "free-role", body["mesh"]

            # Named after the parent, and each a level below it.
            assert all(n.startswith("lead-") for n in names), names
            assert len(set(names)) == 2, names

            # An explicit role is still the caller's to choose.
            explicit = await client.post(
                "/api/sessions/lead/children",
                json={"worktree": "none", "role": "worker"},
                headers=BEARER,
            )
            assert explicit.status == 201, await explicit.text()
            assert (await explicit.json())["mesh"]["role"] == "worker"

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())




def test_children_stay_in_creation_order_when_the_clock_steps_back(home, tmp_path, monkeypatch):
    """A later child lists after an earlier one even if the wall clock stepped
    back between their creations (the listing orders by ``created_at``).

    This test no longer reaches the clock-exhaustion branch of
    ``Session._finish`` -- the stub below falls back to its last stamp -- so
    that branch is measured by
    ``test_a_failure_while_finishing_still_ends_the_session``."""
    from claude_launcher.daemon import manager as manager_mod
    from claude_launcher.daemon import session as session_mod

    _register_py_harness()
    stamps = iter(["2026-10-18T00:00:05+00:00", "2026-10-18T00:00:04+00:00",
                   "2026-10-18T00:00:03+00:00"])
    # manager.py binds its own _utcnow (from .session import), so both names
    # are patched, drawing from the one sequence. The three stamps are for
    # the three creations; anything after them (Session._finish stamps
    # ``exited_at`` too) gets the last stamp rather than a StopIteration --
    # an exhausted iterator here hung the session's shutdown instead of
    # exercising the creation order this test is about (claunch-iufs8).
    last = ["2026-10-18T00:00:03+00:00"]
    def clock():
        try:
            last[0] = next(stamps)
        except StopIteration:
            pass
        return last[0]
    monkeypatch.setattr(session_mod, "_utcnow", clock)
    monkeypatch.setattr(manager_mod, "_utcnow", clock, raising=False)

    async def run():
        mgr = _manager()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(tmp_path), parent="lead"))
            mgr.create(SessionDef(name="w2", harness="py", cwd=str(tmp_path), parent="lead"))
            assert mgr.children("lead") == ["w1", "w2"]
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_failure_while_finishing_still_ends_the_session(home, tmp_path):
    """The head of ``_finish`` (reap, the exit stamp) used to sit outside its
    try (claunch-iufs8), so an exception there left ``_finishing`` up with
    ``_finished`` and the exit event unset -- and ``Session.shutdown`` waits
    on those without a bound. Shutdown must return even when the reap fails."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        try:
            sess = mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))

            def broke(*_args, **_kwargs):
                raise RuntimeError("reap broke")

            sess.pty.reap = broke
            await asyncio.wait_for(sess.shutdown(), 30)
            assert sess._finished is True
            assert sess._exit_event.is_set()
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_failure_in_the_finish_head_still_runs_the_teardown(home, tmp_path):
    """The head and the teardown are two halves (claunch-iufs8.2): a reap that
    raises must not skip the log close, the meta record or the exit stamp.
    Before the split the whole teardown was skipped with it, so a session
    could be archived with no exit recorded at all."""
    _register_py_harness()

    async def run():
        from claude_launcher.daemon import paths

        mgr = _manager()
        try:
            sess = mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))

            def broke(*_args, **_kwargs):
                raise RuntimeError("reap broke")

            sess.pty.reap = broke
            await asyncio.wait_for(sess.shutdown(), 30)
            assert sess._finished is True
            assert sess._exit_event.is_set()
            assert sess._log.closed is True
            meta = json.loads(
                paths.session_dir("lead").joinpath("meta.json").read_text(encoding="utf-8")
            )
            assert meta["exited_at"]
            assert meta["exit_code"] is not None
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_the_exit_stamp_waits_for_a_child_not_yet_collected(home, tmp_path):
    """The fallback exit stamp waits the reap's bound for the status
    (claunch-hc19g).

    When ``reap`` raises, ``_stamp_missing_exit`` reads ``pty.exit_code()``,
    a bare poll. EOF on the master comes a moment before the kernel has a
    status to collect (claunch-0j6gb.1), so under load that one poll read
    None and meta.json was archived with no exit code -- the sweep failure
    of ``test_a_failure_in_the_finish_head_still_runs_the_teardown``. The
    gap is forced here: the first poll answers None as a child still
    exiting does, later polls read the real status.
    """
    _register_py_harness()

    async def run():
        from claude_launcher.daemon import paths

        mgr = _manager()
        try:
            sess = mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))

            def broke(*_args, **_kwargs):
                raise RuntimeError("reap broke")

            real_poll = sess.pty.exit_code
            polls = []

            def not_collected_yet():
                polls.append(1)
                return None if len(polls) == 1 else real_poll()

            sess.pty.reap = broke
            sess.pty.exit_code = not_collected_yet
            await asyncio.wait_for(sess.shutdown(), 30)
            meta = json.loads(
                paths.session_dir("lead").joinpath("meta.json").read_text(encoding="utf-8")
            )
            assert len(polls) >= 2
            assert meta["exit_code"] is not None
            assert sess.exit_code == meta["exit_code"]
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_an_exit_code_never_collected_stays_unknown_within_the_bound(
    home, tmp_path, monkeypatch, caplog
):
    """The other side of the exit stamp's wait (claunch-hc19g): a status
    that never comes leaves ``exit_code`` None -- unknown, not a made-up
    code -- with a warning, and the wait ends at its bound. Without the bound
    the teardown would never reach the record and ``shutdown`` would hang."""
    import logging

    from claude_launcher.daemon import pty_backend

    monkeypatch.setattr(pty_backend, "REAP_TIMEOUT", 0.2)
    _register_py_harness()

    async def run():
        from claude_launcher.daemon import paths

        mgr = _manager()
        try:
            sess = mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))

            def broke(*_args, **_kwargs):
                raise RuntimeError("reap broke")

            polls = []

            def never_collected():
                polls.append(1)
                return None

            sess.pty.reap = broke
            sess.pty.exit_code = never_collected
            with caplog.at_level(logging.WARNING, logger="claude_launcher.daemon.session"):
                await asyncio.wait_for(sess.shutdown(), 30)
            assert sess._finished is True
            meta = json.loads(
                paths.session_dir("lead").joinpath("meta.json").read_text(encoding="utf-8")
            )
            assert meta["exited_at"]
            assert meta["exit_code"] is None
            # 0.2 s at one poll per 0.02 s, plus the stamp's own poll.
            assert 2 <= len(polls) <= 20
            assert any("exit code of 'lead' unknown" in r.getMessage() for r in caplog.records)
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_each_teardown_stage_runs_when_another_one_fails(home, tmp_path):
    """Every step of ``_teardown_after_exit`` carries its own guard
    (claunch-iufs8.2.1): one step that raises must not skip the steps after
    it.

    Before this only the drain and the exit hook were guarded, so a failing
    meta write or exit broadcast skipped the pty close and the hook with
    everything else after it. Each of three steps is broken in turn and the
    steps that follow it are read back -- breaking only one would not show
    whether the others are guarded at all, and a single ``_write_meta``
    failure says nothing about ``_broadcast`` or ``pty.close``.
    """
    _register_py_harness()

    def has_in_order(calls, wanted):
        remaining = iter(calls)
        return all(any(seen == name for seen in remaining) for name in wanted)

    async def run():
        mgr = _manager()
        try:
            # The steps expected to survive each broken step, in order.
            cases = {
                "meta": ["broadcast", "pty-close", "hook"],
                "broadcast": ["pty-close", "hook"],
                "pty-close": ["hook"],
            }
            for broken in cases:
                calls = []
                sess = mgr.create(
                    SessionDef(
                        name=f"lead-{broken}", harness="py", cwd=str(tmp_path)
                    )
                )

                write_meta = sess._write_meta

                def meta_step():
                    calls.append("meta")
                    if broken == "meta":
                        raise RuntimeError("meta broke")
                    return write_meta()

                sess._write_meta = meta_step

                broadcast = sess._broadcast

                def broadcast_step(item):
                    if item[0] == "exit":
                        calls.append("broadcast")
                        if broken == "broadcast":
                            raise RuntimeError("exit broadcast broke")
                    return broadcast(item)

                sess._broadcast = broadcast_step

                pty_close = sess.pty.close

                def pty_step(*args, **kwargs):
                    calls.append("pty-close")
                    if broken == "pty-close":
                        raise RuntimeError("pty close broke")
                    return pty_close(*args, **kwargs)

                sess.pty.close = pty_step

                manager_hook = sess.on_exit

                def exit_hook(session):
                    calls.append("hook")
                    if manager_hook is not None:
                        manager_hook(session)

                sess.on_exit = exit_hook

                await asyncio.wait_for(sess.shutdown(), 30)
                assert sess._finished is True
                assert sess._exit_event.is_set()
                assert has_in_order(calls, cases[broken]), (broken, calls)
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_permitted_model_passes_the_gate_and_then_the_policy(home, tmp_path):
    """The two doors that can refuse a spawn, measured together
    (claunch-1x549.3).

    ``test_an_agents_spawn_files_a_request_and_a_reviewer_does_not`` stands a
    stub in for ``_spawn_child``, so its 201 answers "was this ROUTED to the
    create path" — never "did :func:`spawn.check` allow it". The gate letting
    a request through and the policy refusing it are different verdicts, and
    the expiry wording that told an agent to retry with ``small`` went
    straight into the second (claunch-1x549.2). Both are real here: the
    reviewer names a preset tier, so ``_spawn_model_permission`` says
    nothing, and what happens next is decided by ``spawn.check`` alone.

    The preset resolves through the profile's own model table rather than
    Claude's aliases, so no claude binary is involved: the stand-in harness
    declares the id it resolves to.
    """
    _register_py_harness()
    store.update(lambda doc: doc.update({
        "harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD],
                             "models": ["tiny-model"]}},
    }))
    store.set_profile_field("py", "models", {"small": "tiny-model"})

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="op", harness="py", cwd=str(tmp_path), profile="py"))
            agent = {**BEARER, "X-Claunch-Actor": "agent:op"}
            ask = {"name": "op-rev", "role": "reviewer", "handle": "op-rev",
                   "model": "small", "task": "review the branch"}
            # The stock policy: `model` rides the `allow_args` gate
            # (spawn._GATED_FIELDS), so a request the GATE permitted still
            # ends 403 — and the refusal has to name the key that unlocks it.
            store.update(lambda doc: doc.update({"spawn": {"allow_args": False}}))
            resp = await client.post("/api/sessions/op/children", headers=agent, json=dict(ask))
            assert resp.status == 403, await resp.text()
            assert "spawn.allow_args" in (await resp.json())["error"]
            assert mgr.children("op") == []

            # And with the key open the same request really is created — the
            # other half of the junction, and the one the old expiry sentence
            # promised could not be reached.
            store.update(lambda doc: doc.update({"spawn": {"allow_args": True}}))
            resp = await client.post("/api/sessions/op/children", headers=agent, json=dict(ask))
            doc = await resp.json()
            assert resp.status == 201, doc
            child = mgr.get(doc["session"]["name"])
            assert child.sdef.model == "tiny-model", child.sdef.model
            assert child.sdef.parent == "op"
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_cflow_runs_slot_model_passes_the_stock_policy_and_an_agents_does_not(home, tmp_path):
    """A cflow run's own spawn carries the routing slot's model past
    ``spawn.allow_args`` (claunch-h6qjq).

    improv-worker-v2's round-report names ``routing_slot: report``, and the
    daemon puts the slot's ``model: medium`` on the child request it sends
    as ``cflow:<parent>``. Under the stock policy ``model`` is an
    ``allow_args`` field, so that request is created only because
    :func:`claude_launcher.daemon.api` passes ``person_fields`` for a CFLOW
    actor -- the tests in ``test_medium_model_role`` stand a fake in for the
    spawn callable and cannot see that line. Here both doors are real: the
    run's request is created with the medium model, and the identical body
    sent by an agent still ends 403 on the policy key.
    """
    _register_py_harness()
    store.update(lambda doc: doc.update({
        "harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD],
                             "models": ["mid-model"]}},
        "spawn": {"allow_args": False},
    }))
    store.set_profile_field("py", "models", {"medium": "mid-model"})

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="op", harness="py", cwd=str(tmp_path), profile="py"))
            body = {"name": "op-report", "role": "reviewer", "handle": "op-report",
                    "model": "medium", "task": "write the round report"}

            agent = {**BEARER, "X-Claunch-Actor": "agent:op"}
            resp = await client.post("/api/sessions/op/children", headers=agent, json=dict(body))
            assert resp.status == 403, await resp.text()
            assert "spawn.allow_args" in (await resp.json())["error"]
            assert mgr.children("op") == []

            run_actor = {**BEARER, "X-Claunch-Actor": "cflow:op"}
            resp = await client.post("/api/sessions/op/children", headers=run_actor, json=dict(body))
            doc = await resp.json()
            assert resp.status == 201, doc
            child = mgr.get(doc["session"]["name"])
            assert child.sdef.model == "mid-model", child.sdef.model
            assert child.sdef.parent == "op"
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
