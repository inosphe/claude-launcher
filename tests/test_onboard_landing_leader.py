"""A v2 worker child is wired to the session its landing goes to.

claunch-u7nu3 wired an independent child to its leader; claunch-4ec0k does
the same for a stacked child whose request leaves its parent (the parent has
no landing queue -- improv-coordinator-v2 -- and the request is demoted to
the leader, or the merging ancestor is higher up).

The default ``auto_link`` joins a spawned child to its parent and nothing
else, so a ``relation: independent`` worker under another worker could not
message the leader that takes its landing request (landing-nudge, settle
asks). The spawn's join now connects it to the one leader
:meth:`.landing_route.Router.independent` names -- never a leader of another
repository.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from claude_launcher.daemon import landing_route, onboard
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import MeshError


class _Mesh:
    def __init__(self, members, edges=()):
        self.members = {h: SimpleNamespace(handle=h, session=s, roles=r)
                        for h, (s, r) in members.items()}
        self.edges = {frozenset(e) for e in edges}

    def connected(self, a, b):
        return frozenset((a, b)) in self.edges


class _MeshMgr:
    def __init__(self, mesh, refuse=False):
        self.mesh = mesh
        self.refuse = refuse
        self.links = []

    def get(self, name):
        return self.mesh

    def member_for_session(self, mesh, session):
        return next((m for m in mesh.members.values() if m.session == session), None)

    async def set_member_link(self, name, a, b, *, enabled, actor="", by=""):
        if self.refuse:
            raise MeshError("no such member")
        self.links.append((name, a, b, enabled))
        self.mesh.edges.add(frozenset((a, b)))


def _plan(relation="independent", version=2):
    return onboard.Plan(mesh="claunch", parent="p", workflow="improv-worker-v2",
                        workflow_version=version, cflow_inputs={"relation": relation})


def _run(plan, mm, monkeypatch, target):
    monkeypatch.setattr(onboard, "_landing_target", lambda *a, **k: target)
    return asyncio.run(onboard._landing_leader(plan, "w", "w-h", cwd="/w",
                                               mesh_mgr=mm, manager=object()))


def test_only_an_independent_v2_child_asks_for_its_landing_leader():
    assert _plan().independent
    assert not _plan("stacked").independent
    assert not _plan(version=1).independent
    assert not onboard.Plan(workflow_version=2).independent


def test_the_child_is_connected_to_the_leader_the_router_names(monkeypatch):
    mm = _MeshMgr(_Mesh({"w-h": ("w", ["worker"]), "lead-h": ("s29", ["leader"])}))
    out = _run(_plan(), mm, monkeypatch, ("s29", ""))
    assert out == {"connected": True, "session": "s29", "handle": "lead-h"}
    assert mm.links == [("claunch", "w-h", "lead-h", True)]


def test_an_existing_edge_is_not_made_twice(monkeypatch):
    mm = _MeshMgr(_Mesh({"w-h": ("w", ["worker"]), "lead-h": ("s29", ["leader"])},
                        edges=[("w-h", "lead-h")]))
    assert _run(_plan(), mm, monkeypatch, ("s29", ""))["connected"]
    assert mm.links == []


def test_no_leader_for_this_repository_wires_nobody_and_says_why(monkeypatch):
    why = ("mesh leader: leader 's29' takes landings for another repository "
           "(/repo/claunch), not the worker's (/repo/gds6)")
    mm = _MeshMgr(_Mesh({"w-h": ("w", ["worker"]), "lead-h": ("s29", ["leader"])}))
    out = _run(_plan(), mm, monkeypatch, (None, why))
    assert out == {"connected": False, "why": why}
    assert mm.links == []


def test_a_refused_link_is_reported_and_the_spawn_goes_on(monkeypatch):
    mm = _MeshMgr(_Mesh({"w-h": ("w", ["worker"]), "lead-h": ("s29", ["leader"])}),
                  refuse=True)
    out = _run(_plan(), mm, monkeypatch, ("s29", ""))
    assert out["connected"] is False and out["why"] == "no such member"


def test_the_router_reads_a_parent_the_session_record_does_not_carry_yet(monkeypatch):
    """At the join the child's record may not name its parent; the stated one
    makes the leader beside that parent a sibling of the chain."""
    sessions = {
        "w": SimpleNamespace(exited=False, sdef=SessionDef(name="w", cwd="/w")),
        "p": SimpleNamespace(exited=False, sdef=SessionDef(name="p", cwd="/p")),
        "lead": SimpleNamespace(exited=False, sdef=SessionDef(name="lead", cwd="/l")),
    }
    manager = SimpleNamespace(get=lambda n: sessions[n])
    members = {h: SimpleNamespace(session=h, roles=r) for h, r in
               {"w": ["worker"], "p": ["worker"], "lead": ["leader"]}.items()}
    mesh = SimpleNamespace(
        members=members,
        meshes_for_session=lambda s: [{"mesh": "claunch"}],
        get=lambda n: mesh,
        is_local_member=lambda m, mem: True,
    )
    holders = lambda name, repo: (  # noqa: E731
        [landing_route.Holder("/l", None, True)] if name == "lead" else [])
    monkeypatch.setattr(landing_route.cflow_landing, "common_dir", lambda c: "/repo")
    # The record names a parent that is no session: "lead" is then neither
    # a sibling nor an ancestor. The stated parent "p" (a root) makes it one.
    sessions["w"].sdef = SessionDef(name="w", cwd="/w", parent="ghost")
    router = landing_route.Router(manager, mesh, holders)
    assert router.independent("/w", "w").holder is None
    router = landing_route.Router(manager, mesh, holders)
    found = router.independent("/w", "w", parent="p")
    assert found.owner == "lead", found.why


class _JoinMgr(_MeshMgr):
    """Adds the join-side calls ``onboard._join`` makes."""

    def defer_briefing(self, name):
        import contextlib
        return contextlib.nullcontext()

    async def join(self, mesh, name, **kw):
        member = SimpleNamespace(handle="w-h", session=name, role="worker",
                                 subroles=(), roles=["worker"])
        self.mesh.members["w-h"] = member
        return member

    def briefing_block(self, mesh, member):
        return "brief"


def _mesh_neighbours(mesh):
    mesh.neighbours = lambda h: sorted(
        next(iter(e - {h})) for e in mesh.edges if h in e)
    return mesh


def test_the_join_wires_an_independent_child_and_lists_the_leader(monkeypatch):
    mm = _JoinMgr(_mesh_neighbours(_Mesh({"lead-h": ("s29", ["leader"])})))
    monkeypatch.setattr(onboard, "_landing_target", lambda *a, **k: ("s29", ""))
    out = asyncio.run(onboard._join(_plan(), "w", mesh_mgr=mm, cwd="/w", manager=object()))
    assert out["landing_leader"]["connected"] is True
    assert out["connected_to"] == ["lead-h"]


def test_the_relation_names_only_a_v2_landing_run():
    assert _plan().relation == "independent"
    assert _plan("stacked").relation == "stacked"
    assert _plan(version=1).relation == ""
    assert _plan("sideways").relation == ""
    assert onboard.Plan(workflow_version=2).relation == ""


def test_a_stacked_child_asks_for_its_receiver_with_its_relation(monkeypatch):
    """claunch-4ec0k: the stacked child of a parent with no landing queue
    (improv-coordinator-v2) is demoted to the leader's queue; the join used
    to leave it wired to its parent alone."""
    asked = []
    mm = _JoinMgr(_mesh_neighbours(_Mesh({"lead-h": ("s29", ["leader"])})))
    monkeypatch.setattr(onboard, "_landing_target",
                        lambda *a, **k: asked.append((a, k)) or ("s29", "demoted"))
    out = asyncio.run(onboard._join(_plan("stacked"), "w", mesh_mgr=mm, cwd="/w",
                                    manager=object()))
    assert [a[5] for a, _ in asked] == ["stacked"]
    # The mesh the child will join rides along, and by keyword: the walk
    # cannot read it off the roster before the create joins it, and adding it
    # to the positional list would shift every caller that reads the relation
    # by position (claunch-prcea).
    assert [k.get("mesh") for _, k in asked] == ["claunch"]
    assert out["landing_leader"] == {"connected": True, "session": "s29",
                                     "handle": "lead-h", "why": "demoted"}
    assert out["connected_to"] == ["lead-h"]


def test_a_stacked_child_whose_parent_merges_gets_no_new_edge(monkeypatch):
    mesh = _mesh_neighbours(_Mesh({"p-h": ("p", ["worker", "merger"]),
                                   "lead-h": ("s29", ["leader"])}))
    mm = _JoinMgr(mesh)
    # The join's parent edge is the spawn's ensure_parent_channel; stand it in.
    mesh.edges.add(frozenset(("w-h", "p-h")))
    monkeypatch.setattr(onboard, "_landing_target", lambda *a, **k: ("p", ""))
    out = asyncio.run(onboard._join(_plan("stacked"), "w", mesh_mgr=mm, cwd="/w",
                                    manager=object()))
    assert out["landing_leader"] == {"connected": True, "session": "p", "handle": "p-h"}
    assert mm.links == []


def test_a_receiver_outside_the_childs_mesh_is_reported(monkeypatch):
    mm = _MeshMgr(_Mesh({"w-h": ("w", ["worker"])}))
    out = _run(_plan("stacked"), mm, monkeypatch,
               ("s29", "found in mesh 'other', not the child's own"))
    assert out["connected"] is False and out["session"] == "s29"
    assert "has no member in mesh 'claunch'" in out["why"]
    assert "found in mesh 'other'" in out["why"]
    assert mm.links == []


def test_a_workflow_with_no_landing_relation_asks_nobody(monkeypatch):
    mm = _JoinMgr(_mesh_neighbours(_Mesh({"lead-h": ("s29", ["leader"])})))
    monkeypatch.setattr(onboard, "_landing_target",
                        lambda *a: (_ for _ in ()).throw(AssertionError("asked")))
    plan = onboard.Plan(mesh="claunch", parent="p", workflow="oneshot-job-v2",
                        workflow_version=2, cflow_inputs={"goal": "x"})
    out = asyncio.run(onboard._join(plan, "w", mesh_mgr=mm, cwd="/w", manager=object()))
    assert "landing_leader" not in out and mm.links == []


def _nested(monkeypatch, *, parent_merges, parent_root=False):
    """leader ``lead`` -> worker ``p`` -> child ``w``, all in mesh claunch.
    ``p`` drives a landing queue (a stack) only when ``parent_merges``."""
    sessions = {n: SimpleNamespace(exited=False,
                                   sdef=SessionDef(name=n, cwd=f"/{n}", parent=par))
                for n, par in {"lead": None, "p": None if parent_root else "lead",
                               "w": None}.items()}
    manager = SimpleNamespace(get=lambda n: sessions[n])
    roles = {"w": ["worker"], "p": ["worker"] + (["merger"] if parent_merges else []),
             "lead": ["leader"]}
    members = {h: SimpleNamespace(session=h, roles=r) for h, r in roles.items()}
    mesh = SimpleNamespace(
        members=members,
        meshes_for_session=lambda s: [{"mesh": "claunch"}],
        get=lambda n: mesh,
        is_local_member=lambda m, mem: True,
    )
    queues = {"lead"} | ({"p"} if parent_merges else set())
    holders = lambda name, repo: (  # noqa: E731
        [landing_route.Holder(f"/{name}", None, True)] if name in queues else [])
    monkeypatch.setattr(landing_route.cflow_landing, "common_dir", lambda c: "/repo")
    monkeypatch.setattr(onboard, "_landing_target_router",
                        lambda manager_, mesh_mgr: landing_route.Router(manager, mesh, holders))
    return manager, mesh


def test_nested_receivers_follow_the_relation(monkeypatch):
    """th-3f57d9: under a nested worker, an independent child lands on the
    leader and a stacked one on the worker's stack; with no stack the stacked
    child is demoted to the leader."""
    manager, mesh = _nested(monkeypatch, parent_merges=True)
    assert onboard._landing_target(manager, mesh, "/w", "w", "p", "independent")[0] == "lead"
    assert onboard._landing_target(manager, mesh, "/w", "w", "p", "stacked") == ("p", "")
    manager, mesh = _nested(monkeypatch, parent_merges=False)
    owner, why = onboard._landing_target(manager, mesh, "/w", "w", "p", "stacked")
    # The leader is p's parent, so the ancestor walk reaches it as the
    # merging ancestor; the receiver is still the leader's queue.
    assert owner == "lead" and "stacked demoted to independent" in why


def test_a_checkout_with_no_git_wires_nobody(tmp_path):
    owner, why = onboard._landing_target(object(), object(), str(tmp_path), "w", "p")
    assert owner is None and "no git readable" in why


def test_a_coordinators_stacked_child_is_routed_to_the_root_leader(monkeypatch):
    """The s7154 shape: the parent is a root session with no landing queue
    (improv-coordinator-v2) beside the root leader, and the stacked child's
    request is demoted to that leader."""
    manager, mesh = _nested(monkeypatch, parent_merges=False, parent_root=True)
    owner, why = onboard._landing_target(manager, mesh, "/w", "w", "p", "stacked")
    assert owner == "lead" and "no direct ancestor can take the landing" in why
