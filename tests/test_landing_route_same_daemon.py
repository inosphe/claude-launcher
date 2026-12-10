"""claunch-ayloh: a landing nudge goes to the queue owner's session on this
daemon, not to a same-spelled handle that is another daemon's member."""

from __future__ import annotations

import asyncio

from claude_launcher.daemon import cflow2_triggers as trig_mod
from claude_launcher.daemon.mesh import MeshManager, Member
from claude_launcher.daemon.manager import ManagerError


class _Mgr:
    exit_hooks: list = []

    def __init__(self):
        self.stage_lock = asyncio.Lock()

    def get(self, name):
        raise ManagerError(name)


def _add(mesh, handle, session, machine=""):
    mesh.members[handle] = Member(handle, session, role="worker", wired=True,
                                  machine=machine)


def _daemon(home):
    """Two meshes on one daemon (``me``=pcA). In ``gds6`` the handle s29 is
    pcB's session; this daemon's s29 is only in ``claunch``."""
    mm = MeshManager(_Mgr(), settle=0.01)
    for name in ("gds6", "claunch"):
        mm.create(name)
        mm.get(name).me = "pcA"
        mm.get(name).peers = ["pcA", "pcB"]
    gds6, cl = mm.get("gds6"), mm.get("claunch")
    _add(gds6, "w", "w", "pcA")
    _add(gds6, "s29", "s29", "pcB")
    _add(cl, "w", "w", "pcA")
    _add(cl, "s29", "s29", "pcA")
    cl.set_member_pair("w", "s29", True)
    gds6.set_member_pair("w", "s29", True)
    return mm


def test_the_route_is_the_mesh_that_holds_the_local_owner(home):
    mm = _daemon(home)
    assert mm.landing_route("w", "s29", "gds6") == \
        {"mesh": "claunch", "from": "w", "to": "s29"}


def test_no_local_owner_leaves_the_caller_on_its_own_name(home):
    mm = _daemon(home)
    assert mm.landing_route("w", "s99", "gds6") is None


class _Mesh:
    def __init__(self, route):
        self._route, self.sent = route, []

    def landing_route(self, sender, owner, prefer=""):
        return self._route

    async def send(self, name, sender, to, body, *, type="say", **kw):
        self.sent.append((name, sender, to, kw))
        return {"id": "msg-1"}


def _trig():
    return {"do": "landing-nudge", "landing": {
        "request": {"owner": "s29", "tip": "abc", "issues": ["claunch-x"]},
        "nudge": 1, "mesh": "gds6", "issue": "claunch-x"}}


def test_the_daemon_nudge_uses_the_resolved_mesh_and_handle():
    mesh = _Mesh({"mesh": "claunch", "from": "w", "to": "s29"})
    ok, _ = asyncio.run(trig_mod.landing_nudge(mesh, "w", _trig()))
    assert ok
    assert mesh.sent == [("claunch", "w", "s29", {"sender_is_handle": True})]


def test_the_route_note_names_the_command():
    mesh = _Mesh({"mesh": "claunch", "from": "w", "to": "s29"})
    note = trig_mod._nudge_route_note(mesh, "w", "s29")
    assert "claunch mesh send claunch s29" in note
    assert trig_mod._nudge_route_note(_Mesh(None), "w", "s29") == ""


def test_an_owner_in_a_mesh_the_sender_is_not_in_is_not_chosen(home):
    """A local s29 that the sender shares no mesh with is not a route: the
    caller keeps the name it had (the remote member or the advice)."""
    mm = _daemon(home)
    mm.get("claunch").members.pop("w")
    assert mm.landing_route("w", "s29", "gds6") is None
    mm = _daemon(home)
    mm.get("claunch").set_member_pair("w", "s29", False)
    assert mm.landing_route("w", "s29", "gds6") is None


def test_push_landing_names_the_nudge_route_in_its_answer(monkeypatch):
    """The 'landing request routed' block's detail is what the worker's own
    nudge follows: it must carry the mesh and handle of the local owner."""
    import types

    from claude_launcher.daemon import landing_route

    holder = types.SimpleNamespace(version="v2", cwd="/r", run="s29@main")

    class _Found:
        def __init__(self):
            self.holder, self.owner = holder, "s29"

        def note(self):
            return ""

    class _Router:
        def __init__(self, *a, **kw):
            pass

        def independent(self, cwd, session):
            return _Found()

    monkeypatch.setattr(trig_mod, "landing_holders", lambda *a, **k: [])
    monkeypatch.setattr(trig_mod, "landing_slots", lambda *a, **k: [])
    monkeypatch.setattr(landing_route, "Router", _Router)
    monkeypatch.setattr(trig_mod, "push_v2", lambda *a, **k: (True, "queued in s29@main"))
    mesh = _Mesh({"mesh": "claunch", "from": "w", "to": "s29"})
    ok, detail = trig_mod.push_landing(
        object(), mesh, cwd="/r", session="w", target="leader",
        items=[{"issue": "claunch-x", "tip": "abc"}], cwds=[])
    assert ok
    assert "queued in s29@main" in detail
    assert 'claunch mesh send claunch s29 "..."' in detail
