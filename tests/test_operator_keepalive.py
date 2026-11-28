"""Operator sessions carry keep-alive, granted once (claunch-higqx, claunch-rbl1f).

What has to hold:
  - an operator session -- bound to an Operator v2 record, or holding the
    ``operator`` role on a mesh -- that has never been granted keep-alive gets
    ``keep_alive`` and the grant marker ``keep_alive_granted``, and no other
    session is touched;
  - the grant is made once: a flag the user clears on a granted session stays
    cleared through the next pass and through a daemon restart, because the
    marker is history and the flag is state;
  - the migration has two branches, each pinned: a marker-less session whose
    flag is already on is granted in place (the flag is not written), and a
    marker-less operator whose flag is off is switched on in that pass;
  - the daemon's own path runs it: ``__main__._operator_keepalive`` -- the
    function boot calls and the hold clock's ``before`` hook -- grants once
    and leaves a cleared flag alone on the next boot. This is a path test on
    purpose (claunch-rbl1f): a unit call on ``ensure`` alone would stay green
    if somebody put "set it on every pass" back in;
  - a granted operator whose flag was cleared is eligible for the idle hold,
    which is what the user's "keep it off" is for;
  - the Operator v2 start route sets the flag and the marker on the session it
    binds;
  - an unreadable reader changes nothing, and the pre-pass runs before each
    sweep without stopping it.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from claude_launcher.daemon import hold as hold_mod
from claude_launcher.daemon import operator_keepalive
from claude_launcher.daemon.harness import SessionDef


class FakeSession:
    def __init__(
        self, name, exited=False, held_at=None, kill_requested=False,
        keep_alive=False, keep_alive_granted=False,
    ):
        self.sdef = SimpleNamespace(
            name=name, keep_alive=keep_alive,
            keep_alive_granted=keep_alive_granted,
        )
        self.exited = exited
        self.held_at = held_at
        self.kill_requested = kill_requested


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}
        self.set_calls = []

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        return self.sessions[name]

    def set_keep_alive(self, name, on):
        self.set_calls.append(("keep_alive", name, on))
        session = self.sessions[name]
        session.sdef = SimpleNamespace(**{**vars(session.sdef), "keep_alive": bool(on)})
        return session

    def set_keep_alive_granted(self, name, on):
        self.set_calls.append(("granted", name, on))
        session = self.sessions[name]
        session.sdef = SimpleNamespace(
            **{**vars(session.sdef), "keep_alive_granted": bool(on)}
        )
        return session


class FakeOperators:
    def __init__(self, *names):
        self.names = set(names)

    def operator_names(self):
        return set(self.names)


class FakeMesh:
    def __init__(self, roles):
        self.roles = roles

    def meshes_for_session(self, name):
        role = self.roles.get(name)
        return [{"mesh": "m", "role": role, "roles": [role]}] if role else []


def _flags(manager):
    return {n: s.sdef.keep_alive for n, s in manager.sessions.items()}


def _markers(manager):
    return {n: s.sdef.keep_alive_granted for n, s in manager.sessions.items()}


def test_operator_sessions_are_granted_once_and_others_are_not():
    manager = FakeManager(
        FakeSession("opv2"), FakeSession("meshop"), FakeSession("worker"),
        FakeSession("held-op", exited=True, held_at=1.0),
        FakeSession("ended-op", exited=True),
        FakeSession("dying-op", kill_requested=True),
    )
    changed = operator_keepalive.ensure(
        manager,
        operators=FakeOperators("opv2", "held-op", "ended-op", "dying-op"),
        mesh_mgr=FakeMesh({"meshop": "operator", "worker": "worker"}),
    )
    assert sorted(changed) == ["held-op", "meshop", "opv2"]
    assert _flags(manager) == {
        "opv2": True, "meshop": True, "worker": False, "held-op": True,
        "ended-op": False, "dying-op": False,
    }
    assert _markers(manager) == {
        "opv2": True, "meshop": True, "worker": False, "held-op": True,
        "ended-op": False, "dying-op": False,
    }


def test_a_granted_session_is_never_granted_again_and_a_cleared_flag_stays_cleared():
    manager = FakeManager(
        FakeSession("op", keep_alive=True, keep_alive_granted=True),
    )
    ops = FakeOperators("op")
    assert operator_keepalive.ensure(manager, operators=ops) == []
    assert manager.set_calls == []

    manager.set_keep_alive("op", False)
    manager.set_calls.clear()
    assert operator_keepalive.ensure(manager, operators=ops) == []
    assert manager.set_calls == []
    assert manager.sessions["op"].sdef.keep_alive is False
    assert manager.sessions["op"].sdef.keep_alive_granted is True


def test_marker_less_session_with_the_flag_on_is_granted_in_place():
    """The upgrade path: record the grant, leave the flag exactly as it was."""
    manager = FakeManager(
        FakeSession("op", keep_alive=True, keep_alive_granted=False),
    )
    assert operator_keepalive.ensure(manager, operators=FakeOperators("op")) == ["op"]
    assert manager.set_calls == [("granted", "op", True)]
    assert manager.sessions["op"].sdef.keep_alive is True
    assert manager.sessions["op"].sdef.keep_alive_granted is True


def test_marker_less_operator_with_the_flag_off_is_switched_on():
    manager = FakeManager(
        FakeSession("op", keep_alive=False, keep_alive_granted=False),
    )
    assert operator_keepalive.ensure(manager, operators=FakeOperators("op")) == ["op"]
    assert manager.set_calls == [("keep_alive", "op", True), ("granted", "op", True)]
    assert manager.sessions["op"].sdef.keep_alive is True
    assert manager.sessions["op"].sdef.keep_alive_granted is True


class _Quiet:
    """A live session as :func:`hold.eligible` reads it."""

    def __init__(self, *, keep_alive, keep_alive_granted):
        self.sdef = SimpleNamespace(
            name="op", keep_alive=keep_alive,
            keep_alive_granted=keep_alive_granted,
        )
        self.exited = False
        self.held_at = None
        self.kill_requested = False

    def status(self):
        from claude_launcher.daemon.session import STATUS_IDLE
        return STATUS_IDLE

    def viewers(self):
        return 0

    def pending_deliveries(self):
        return []

    def quiet_for(self, now=None):
        return 7200.0


class _Resumable:
    def resumable(self, session):
        return True


def test_a_granted_operator_whose_flag_was_cleared_becomes_hold_eligible():
    granted_off = _Quiet(keep_alive=False, keep_alive_granted=True)
    granted_on = _Quiet(keep_alive=True, keep_alive_granted=True)
    assert hold_mod.eligible(_Resumable(), granted_off, 3600.0) is True
    assert hold_mod.eligible(_Resumable(), granted_on, 3600.0) is False


def test_the_boot_path_grants_once_and_the_next_boot_leaves_a_cleared_flag_alone(tmp_path):
    """Drive ``__main__._operator_keepalive`` -- the function boot calls.

    The manager is the real :class:`SessionManager` (its ``set_keep_alive`` and
    ``set_keep_alive_granted`` and ``persist`` are what run); only the operator
    roster is a stand-in, which is all the daemon's readers are. A session is
    put in as a *held* record so ``_candidate`` accepts it without a process.
    """
    from claude_launcher.daemon import __main__ as daemon_main
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.session import DeadSession

    manager = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)
    for name in ("op-held", "worker-held"):
        manager._sessions[name] = DeadSession(
            SessionDef(name=name, harness="py", cwd=str(tmp_path)),
            exit_code=0, held_at="2026-11-29T00:00:00+00:00",
        )
    app = {"operators_v2": FakeOperators("op-held")}

    daemon_main._operator_keepalive(manager, app, None)
    assert manager.get("op-held").sdef.keep_alive is True
    assert manager.get("op-held").sdef.keep_alive_granted is True
    assert manager.get("worker-held").sdef.keep_alive is False
    assert manager.get("worker-held").sdef.keep_alive_granted is False

    # The user turns it off; the next boot (or hold pass) must not undo that.
    manager.set_keep_alive("op-held", False)
    daemon_main._operator_keepalive(manager, app, None)
    assert manager.get("op-held").sdef.keep_alive is False
    assert manager.get("op-held").sdef.keep_alive_granted is True


def test_the_grant_marker_round_trips_and_an_old_record_reads_as_never_granted():
    old = SessionDef.from_dict({"name": "s", "harness": "claude", "cwd": "/w"})
    assert old.keep_alive_granted is False
    assert "keep_alive_granted" not in old.to_dict()

    granted = replace(old, keep_alive_granted=True)
    assert granted.to_dict()["keep_alive_granted"] is True
    assert SessionDef.from_dict(granted.to_dict()).keep_alive_granted is True


def test_unreadable_readers_change_nothing_and_do_not_raise():
    class Broken:
        def operator_names(self):
            raise OSError("record unreadable")

    manager = FakeManager(FakeSession("op"))
    assert operator_keepalive.ensure(manager, operators=Broken()) == []
    assert _flags(manager) == {"op": False}
    assert _markers(manager) == {"op": False}


def test_hold_clock_runs_the_pre_pass_before_each_sweep(monkeypatch):
    order = []
    monkeypatch.setattr(hold_mod, "sweep", lambda *a, **k: order.append("sweep"))

    def before():
        order.append("before")
        if len(order) == 1:
            raise RuntimeError("first pre-pass fails")

    async def go():
        clock = hold_mod.HoldClock(object(), interval=0.01, config=lambda: {}, before=before)
        clock.start()
        while order.count("sweep") < 2:
            await asyncio.sleep(0.01)
        await clock.stop()

    asyncio.run(go())
    assert order[:4] == ["before", "sweep", "before", "sweep"]


def test_start_route_sets_the_flag_and_the_marker_on_the_bound_session(tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import operators_v2

    monkeypatch.setattr(operators_v2.projects, "require", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(operators_v2.projects, "names", lambda doc=None: ["beta"])
    manager = FakeManager()
    app = web.Application()
    app["manager"] = manager

    async def create(request, body):
        session = FakeSession("op-new")
        session.sdef = SimpleNamespace(
            name="op-new", project="beta", cwd="", task=None,
            issue=None, keep_alive=False, keep_alive_granted=False,
        )
        manager.sessions["op-new"] = session
        return 201, {"name": "op-new"}

    operators_v2.install(app, create=create)
    app["operators_v2"].root = tmp_path / "operators"
    app["operators_v2"].cache = None

    async def go():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            op = await (await client.post("/api/operators", json={"name": "Beta", "projects": ["beta"]})).json()
            resp = await client.post(f"/api/operators/{op['id']}/start", json={"profile": "p"})
            assert resp.status == 201
            return await resp.json()
        finally:
            await client.close()

    payload = asyncio.run(go())
    assert payload["keep_alive"] is True
    assert manager.set_calls == [("keep_alive", "op-new", True), ("granted", "op-new", True)]
    assert manager.sessions["op-new"].sdef.keep_alive is True
    assert manager.sessions["op-new"].sdef.keep_alive_granted is True
