"""Spawn delegations (claunch-rlta1): the children a Fleet launch lets its
root make and end with no approval card.

What these pin:

* the store: a launch's delegation row, its members, revocation;
* :func:`spawn_delegation.match` -- inside only for the holder, the delegated
  workflow, the allowed body fields (s1433 review (1)), a live root run, and
  a free place under the cap; a gone holder or an ended root run revokes the
  row (review (2));
* :func:`spawn_delegation.reapable` -- only a member the holder made there,
  and only while it holds no open issue (review (3));
* the routes: a delegated spawn is created at once with the row's placement
  and the person as creator; one outside the delegation answers 202 (the
  card); a delegated member holding no issue is killed at once, one holding
  an open scope goes to the kill card.
"""
from __future__ import annotations

import asyncio
import sys
import time

import pytest

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import actors, paths, spawn_delegation as sd
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_kill_gate import _FakeSession, _manager as _fake_manager

BEARER = {"Authorization": "Bearer sekrit"}
WAIT = "import sys\nprint('READY')\nfor line in sys.stdin:\n    pass\n"

GROUP = {"group": "w", "label": "워커", "workflow": "milestone-worker-v2",
         "root_workflow": "milestone-scheduler-v2", "max": 2, "handle": "w{n}",
         "mesh": "spec-fleet-m", "role": "worker", "workspace": "ws",
         "worktree": "spec-fleet-m-{handle}", "profile": "glm", "model": "small"}
USER = {"kind": "user", "via": "web"}


def _row(**over):
    return sd.record(launch="fl-1", holder="sched", group={**GROUP, **over},
                     by="user (web)", by_actor=USER)


def _always(_name):
    return True


def _running(_holder, _workflow):
    return "running"


# --------------------------------------------------------------------------- #
# the store and the checks
# --------------------------------------------------------------------------- #

def test_a_row_is_kept_per_launch_group_and_holder(home):
    row = _row()
    assert row["id"].startswith("dl-") and row["created"] == [] and row["revoked"] == ""
    assert sd.of_holder("sched") == [row] and sd.of_launch("fl-1") == [row]
    sd.add_created(row["id"], "spec-fleet-m-w1")
    sd.add_created(row["id"], "spec-fleet-m-w1")
    assert sd.get(row["id"])["created"] == ["spec-fleet-m-w1"]
    sd.revoke(row["id"], "test")
    assert sd.of_holder("sched") == [] and sd.of_holder("sched", live_only=False)


def test_a_spawn_inside_the_delegation_matches(home):
    row = _row()
    got, why = sd.match("sched", {"workflow": "milestone-worker-v2",
                                  "cflow_inputs": {"issue": "x-1", "spec": "m"},
                                  "beads": "existing-pending"},
                        alive=_always, run_state=_running)
    assert got["id"] == row["id"] and why == ""


@pytest.mark.parametrize("body, needle", [
    ({"workflow": "improv-worker-v2"}, "is not delegated"),
    ({"workflow": "milestone-worker-v2", "profile": "fable"}, "outside the delegation: profile"),
    ({"workflow": "milestone-worker-v2", "workspace": "other"}, "workspace"),
    ({"workflow": "milestone-worker-v2", "worktree": "auto"}, "worktree"),
    ({"workflow": "milestone-worker-v2", "role": "leader"}, "role"),
    ({"workflow": "milestone-worker-v2", "mesh": "elsewhere"}, "mesh"),
    ({"workflow": "milestone-worker-v2", "connect": ["x"]}, "connect"),
    ({"workflow": "milestone-worker-v2", "prompt_packs": ["p"]}, "prompt_packs"),
    ({"workflow": "milestone-worker-v2", "fork": True}, "fork"),
    ({"workflow": "milestone-worker-v2", "beads": False}, "starts with no issue"),
    ({"workflow": "milestone-worker-v2", "issue": "x-1"}, "issue"),
])
def test_a_field_or_workflow_outside_the_delegation_does_not_match(home, body, needle):
    _row()
    got, why = sd.match("sched", body, alive=_always, run_state=_running)
    assert got is None and needle in why, why


def test_another_session_holds_nothing(home):
    _row()
    got, why = sd.match("intruder", {"workflow": "milestone-worker-v2"},
                        alive=_always, run_state=_running)
    assert got is None and why == "no delegation"


def test_the_cap_counts_live_members_only(home):
    row = _row()
    sd.add_created(row["id"], "m1")
    sd.add_created(row["id"], "m2")
    live = {"sched", "m1", "m2"}
    body = {"workflow": "milestone-worker-v2"}
    got, why = sd.match("sched", body, alive=lambda n: n in live, run_state=_running)
    assert got is None and "2 live of at most 2" in why
    live.discard("m2")   # one member exited: its place is free again
    got, _ = sd.match("sched", body, alive=lambda n: n in live, run_state=_running)
    assert got is not None


def test_a_gone_holder_revokes_its_rows(home):
    row = _row()
    got, why = sd.match("sched", {"workflow": "milestone-worker-v2"},
                        alive=lambda n: n != "sched", run_state=_running)
    assert got is None and why == "holder session ended"
    assert sd.get(row["id"])["revoked"] == "holder session ended"


def test_an_ended_root_run_revokes_and_a_missing_one_waits(home):
    row = _row()
    body = {"workflow": "milestone-worker-v2"}
    got, why = sd.match("sched", body, alive=_always, run_state=lambda h, w: "")
    assert got is None and "no live run" in why and not sd.get(row["id"])["revoked"]
    got, why = sd.match("sched", body, alive=_always, run_state=lambda h, w: "ended")
    assert got is None and "ended" in why
    assert "milestone-scheduler-v2 ended" in sd.get(row["id"])["revoked"]


def test_the_child_body_takes_its_placement_from_the_row(home):
    row = _row()
    body = sd.child_body(row, {"workflow": "milestone-worker-v2",
                               "cflow_inputs": {"issue": "x-1"}}, name="spec-fleet-m-w1")
    assert body == {"workflow": "milestone-worker-v2", "cflow_inputs": {"issue": "x-1"},
                    "name": "spec-fleet-m-w1", "beads": "existing-pending",
                    "mesh": "spec-fleet-m", "role": "worker", "workspace": "ws",
                    "worktree": "spec-fleet-m-w1", "profile": "glm",
                    "model": "small", "task": body["task"]}
    assert row["id"] in body["task"]


def test_the_row_carries_the_groups_prompt_packs_to_the_child(home):
    """claunch-po8mi: the packs the launch's preset chose for the group are
    the row's, so a worker made later opens with them; the agent cannot add
    its own -- ``prompt_packs`` in its body is outside the delegation."""
    row = _row(prompt_packs=["beads"])
    assert sd.get(row["id"])["prompt_packs"] == ["beads"]
    body = sd.child_body(row, {"workflow": "milestone-worker-v2"}, name="spec-fleet-m-w1")
    assert body["prompt_packs"] == ["beads"]
    assert "prompt_packs" not in sd.child_body(_row(), {"workflow": "milestone-worker-v2"},
                                               name="spec-fleet-m-w2")
    assert "prompt_packs" in sd.body_refusal({"workflow": "milestone-worker-v2",
                                              "prompt_packs": ["beads"]})


def test_a_row_recorded_before_packs_gives_none(home):
    """A row an older launch recorded has no ``prompt_packs``: its workers
    open as before, and the row is not filled in after the fact."""
    row = {k: v for k, v in _row().items() if k != "prompt_packs"}
    assert "prompt_packs" not in sd.child_body(row, {"workflow": "milestone-worker-v2"},
                                               name="spec-fleet-m-w1")


def test_a_member_name_skips_taken_ones(home):
    row = _row()
    taken = {"spec-fleet-m-w1", "spec-fleet-m-w2"}
    assert sd.member_name(row, _always, lambda n: n in taken) == "spec-fleet-m-w3"


def test_a_member_is_reapable_only_without_open_work(home):
    row = _row()
    sd.add_created(row["id"], "m1")
    got, _ = sd.reapable("sched", "m1", holds_open=lambda t: False)
    assert got is not None
    got, why = sd.reapable("sched", "m1", holds_open=lambda t: True)
    assert got is None and "open issue" in why
    got, why = sd.reapable("sched", "m1", holds_open=lambda t: None)
    assert got is None and "could not tell" in why
    got, why = sd.reapable("sched", "stranger", holds_open=lambda t: False)
    assert got is None and "not a member" in why
    got, why = sd.reapable("other", "m1", holds_open=lambda t: False)
    assert got is None


# --------------------------------------------------------------------------- #
# the routes
# --------------------------------------------------------------------------- #

def _register(name: str, child: str) -> None:
    store.update(lambda doc: doc.setdefault("harnesses", {}).update(
        {name: {"command": [sys.executable, "-u", "-c", child]}}))
    if not profile.resolve(name).exists():
        lineage.set_harness(profile.create(name), name)


async def _serve(mgr, app=None):
    from aiohttp.test_utils import TestClient, TestServer
    if app is None:
        mm = MeshManager(mgr, root=paths.daemon_dir() / "mesh-test")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_a_delegated_spawn_is_created_at_once_and_one_outside_waits(home, tmp_path, monkeypatch):
    from claude_launcher.daemon import api

    _register("w", WAIT)
    # The route test uses a workflow of "-" (none): a real v2 run needs a
    # chart in the child's directory, which this test does not set up.
    sd.record(launch="fl-1", holder="lead", by="user (web)", by_actor=USER,
              group={**GROUP, "workflow": "-", "root_workflow": "", "mesh": "",
                     "workspace": "", "worktree": "", "profile": "w", "model": "",
                     "max": 1, "handle": "lead-w{n}"})
    # No board in this test: a member that asks for no issue starts without one.
    monkeypatch.setattr(api, "_spawn_model_permission", lambda manager, parent, body: "")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        agent = {**BEARER, actors.HEADER: "agent:lead"}
        try:
            mgr.create(SessionDef(name="lead", harness="w", profile="w", cwd=str(tmp_path)))
            resp = await client.post("/api/sessions/lead/children", headers=agent,
                                     json={"workflow": "-", "beads": "existing-pending"})
            body = await resp.json()
            assert resp.status == 201, body
            assert body["delegated"].startswith("dl-")
            made = body["session"]["name"]
            assert made == "lead-w1"
            # the person who launched is the creator, not the agent
            assert mgr.get(made).sdef.created_by["kind"] == "user"
            assert sd.of_holder("lead")[0]["created"] == [made]
            # the cap (1) is reached: the next one goes to the card
            resp = await client.post("/api/sessions/lead/children", headers=agent,
                                     json={"workflow": "-", "beads": "existing-pending"})
            assert resp.status == 202 and (await resp.json())["pending"] is True
            # a field outside the delegation goes to the card too
            resp = await client.post("/api/sessions/lead/children", headers=agent,
                                     json={"workflow": "-", "prompt_packs": ["x"]})
            assert resp.status == 202
            # the children listing says what the delegation still allows
            resp = await client.get("/api/sessions/lead/children", headers=BEARER)
            (d,) = (await resp.json())["delegations"]
            assert (d["max"], d["live"], d["members"]) == (1, 1, [made])
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_delegated_member_without_work_is_killed_at_once(home):
    async def run():
        lead = _FakeSession("lead")
        idle = _FakeSession("idle", parent="lead")
        busy = _FakeSession("busy", parent="lead")
        other = _FakeSession("other", parent="lead")
        mgr = _fake_manager(lead, idle, busy, other)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())

        async def no_winddown(session, manager, by=None):
            return False

        async def view(session, **_kw):
            name = session.sdef.name
            issues = ([{"id": "x-1", "status": "open", "assignee": "busy",
                        "labels": ["decision"]}] if name == "busy" else [])
            return {"available": True, "root": "/b", "issues": issues}

        app["beads"].begin_winddown = no_winddown
        app["beads"].session_view = view
        row = sd.record(launch="fl-1", holder="lead", group=GROUP, by="user (web)",
                        by_actor=USER)
        sd.add_created(row["id"], "idle")
        sd.add_created(row["id"], "busy")
        client = await _serve(mgr, app)
        agent = {**BEARER, actors.HEADER: "agent:lead"}
        try:
            resp = await client.post("/api/sessions/idle/kill", json={}, headers=agent)
            assert resp.status == 200, await resp.text()
            assert idle.killed is True
            # a parked member (assignee of an open decision-wait scope): the card
            resp = await client.post("/api/sessions/busy/kill", json={}, headers=agent)
            assert resp.status == 202 and busy.killed is False
            # a child not made under the delegation: the card
            resp = await client.post("/api/sessions/other/kill", json={}, headers=agent)
            assert resp.status == 202 and other.killed is False
        finally:
            await client.close()

    asyncio.run(run())
