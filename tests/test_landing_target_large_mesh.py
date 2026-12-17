"""tests/test_landing_target_large_mesh.py

``claunch gate landing-target`` on a daemon whose meshes are large
(claunch-w3hhl).

On 2026-11-24 the gate's daemon call ran past its 30 s limit on this
machine, with and without ``--connect --join``. The claunch mesh then had
about 3.7k members. It now has about 5.2k, spread over about 4.1k meshes
holding about 16.5k members in all (2026-12-14). The issue's completion
criterion is a handler that stays within a bound on a roster of thousands.

Two parts of the answer read the rosters:

* the Router's leader walk (``landing_route.Router.leader`` and its wide
  pass over every mesh), behind ``GET /api/cflow2/landing-target``;
* the channel the ``/connect`` route opens (``api._open_landing_channel``),
  including the ``join=1`` branch that enrols the worker in the receiver's
  mesh.

Each test checks two things. One is a wall-clock bound far below the gate's
30 s, so that only an order-of-magnitude regression fails it. The other is a
count that does not depend on the machine's speed: the expensive per-leader
step (reading a leader's landing queue) and the roster writes must not grow
with the number of members.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from claude_launcher.daemon import api, landing_route
from claude_launcher.daemon.mesh import MeshManager

#: Far below the gate's 30 s (``gates/landing_target.TIMEOUT``). Measured on
#: this machine: 0.02-0.2 s for the work below.
BOUND = 5.0


# --------------------------------------------------------------------------- #
# The Router's walk over a large registry
# --------------------------------------------------------------------------- #

class _Member:
    __slots__ = ("session", "roles")

    def __init__(self, session: str, role: str) -> None:
        self.session = session
        self.roles = [role]


class _Mesh:
    def __init__(self, name: str, members) -> None:
        self.name = name
        self.members = {m.session: m for m in members}


class _Registry:
    """The slice of ``MeshManager`` the Router reads, over ``meshes``."""

    machine = ""

    def __init__(self, meshes) -> None:
        self._m = {m.name: m for m in meshes}
        self._by_session = {}
        for mesh in meshes:
            for session in mesh.members:
                self._by_session.setdefault(session, []).append({"mesh": mesh.name})

    def meshes_for_session(self, name):
        return list(self._by_session.get(name, ()))

    def list(self):
        return [self._m[k] for k in sorted(self._m)]

    def get(self, name):
        return self._m[name]

    def is_local_member(self, mesh, member):
        return True


def _registry(meshes: int, per_mesh: int, leader_mesh: str):
    """``meshes`` meshes of ``per_mesh`` workers each. The worker ``w0`` is
    in ``own`` only, and the one leader, ``s29``, is in ``leader_mesh`` only:
    the walk must go through the wide pass to find it, as the issue's
    ``found_in`` case did."""
    out = [_Mesh("own", [_Member("w0", "worker")]
                 + [_Member(f"own-{i}", "worker") for i in range(per_mesh)])]
    for k in range(meshes):
        name = f"m{k:05d}"
        members = [_Member(f"{name}-{i}", "worker") for i in range(per_mesh)]
        if name == leader_mesh:
            members.append(_Member("s29", "leader"))
        out.append(_Mesh(name, members))
    return _Registry(out)


def _route(monkeypatch, registry):
    """Answer the probe for ``w0`` over ``registry``; return the answer and
    how often the walk asked for a leader's landing queue and for a
    session record."""
    from claude_launcher.daemon import cflow2_triggers, landing_route_cache

    monkeypatch.setattr(landing_route.cflow_landing, "common_dir", lambda c: "/repo")
    # These tests measure the search itself; a second ask answered from the
    # route record (claunch-9hb8z.1) would count a different path.
    monkeypatch.setattr(landing_route_cache, "DEFAULT", None)
    asked = {"holders": 0, "session": 0}

    def fake_landing_holders(manager, cwds, **kwargs):
        def holders(session, repo):
            asked["holders"] += 1
            return ([landing_route.Holder("/repo", "main", True, "v2")]
                    if session == "s29" else [])
        return holders

    monkeypatch.setattr(cflow2_triggers, "landing_holders", fake_landing_holders)
    monkeypatch.setattr(cflow2_triggers, "landing_slots",
                        lambda manager, cwds, holders=None: None)

    def get(name):
        asked["session"] += 1
        if name in ("s29", "w0"):
            return SimpleNamespace(exited=False, held_at=None, created_at="",
                                   sdef=SimpleNamespace(parent=None, cwd="/w"))
        raise KeyError(name)

    manager = SimpleNamespace(get=get)
    t0 = time.perf_counter()
    doc = api._landing_target(manager, registry, ["/w"], "/w", "w0@main", "independent")
    return doc, time.perf_counter() - t0, asked


def test_the_wide_walk_over_thousands_of_meshes_stays_within_the_bound(monkeypatch):
    """4,000 meshes and 16,000 members, the size of this machine's registry,
    with the only leader in the last mesh the walk reaches."""
    registry = _registry(meshes=4000, per_mesh=4, leader_mesh="m03999")
    doc, took, asked = _route(monkeypatch, registry)
    assert doc["owner"] == "s29", doc
    assert doc["found_in"] == "m03999", doc
    assert took < BOUND, f"the walk took {took:.2f}s"
    # One leader in the registry: its queue is read once, whatever the
    # number of members or meshes.
    assert asked["holders"] <= 2, asked


def test_the_walks_queue_reads_follow_the_leaders_not_the_members(monkeypatch):
    """The same walk over 5,000 members in one mesh and over 50: the number
    of landing-queue reads and session lookups is the same. A walk that read
    a queue, or looked a session up, per member would scale with the roster
    and is what this catches without a timer."""
    counts = []
    for per_mesh in (50, 5000):
        registry = _registry(meshes=3, per_mesh=per_mesh, leader_mesh="m00002")
        doc, took, asked = _route(monkeypatch, registry)
        assert doc["owner"] == "s29", doc
        assert took < BOUND, f"{per_mesh} members per mesh: {took:.2f}s"
        counts.append(asked)
    assert counts[0] == counts[1], counts


# --------------------------------------------------------------------------- #
# The channel ``/connect`` opens, on a real MeshManager with a large mesh
# --------------------------------------------------------------------------- #

class _Sessions:
    """The slice of ``SessionManager`` a join and a roster read touch."""

    def __init__(self, names) -> None:
        self.names = set(names)

    def get(self, name):
        if name not in self.names:
            raise KeyError(name)

        async def deliver(block):
            return True

        async def capture(n=200):
            return []

        return SimpleNamespace(
            exited=False, status=lambda: "idle", keyboard_busy=lambda: False,
            deliver=deliver, capture=capture,
            sdef=SimpleNamespace(parent=None, profile=None),
        )

    def ancestors(self, name):
        return []

    def direct_kin(self, a, b):
        return False


async def _large_mesh(tmp_path, workers: int):
    """A real ``MeshManager`` whose ``claunch`` mesh has ``workers`` workers
    and the leader ``s29``, and whose ``gds6`` mesh has only ``w1``.

    Joining thousands of members one by one takes tens of seconds and leaves
    one background task per join, so the roster is built by joining a
    template member once and copying its record ``workers`` times into
    ``mesh.json``; a second manager then loads that file, as the daemon does
    at start-up."""
    root = tmp_path / "mesh"
    names = {"w1", "s29", "x"} | {f"x{i}" for i in range(workers)}
    seed = MeshManager(_Sessions(names), settle=0.05, root=root)
    seed.machine = ""
    seed.create("claunch")
    seed.create("gds6")
    await seed.join("claunch", "s29", handle="s29", role="leader")
    await seed.join("claunch", "x", handle="x", role="worker")
    await seed.join("gds6", "w1", handle="w1", role="worker")
    for task in [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
        task.cancel()

    path = root / "claunch" / "mesh.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    template = doc["members"].pop("x")
    for i in range(workers):
        doc["members"][f"x{i}"] = {**template, "handle": f"x{i}", "session": f"x{i}"}
    path.write_text(json.dumps(doc), encoding="utf-8")

    mm = MeshManager(_Sessions(names), settle=0.05, root=root)
    mm.machine = ""
    mm.load_all()
    assert len(mm.get("claunch").members) == workers + 1
    return mm


def test_joining_a_mesh_of_thousands_to_reach_the_receiver_stays_within_the_bound(
        tmp_path, monkeypatch):
    """The ``--connect --join`` case of the issue: the receiver ``s29`` is
    only in a mesh of 5,000 members that the worker is not in. The join, the
    edge and the answer stay within the bound, and the roster files are
    written a fixed number of times -- one write per member was claunch-noib2
    (682 edge cuts, each rewriting mesh.json, held the daemon)."""
    monkeypatch.setattr(api, "_run_mesh_name", lambda cwd, sc: "gds6")

    async def run():
        mm = await _large_mesh(tmp_path, 5000)
        writes = {"n": 0}
        persist = mm._persist_def

        def counted(mesh):
            writes["n"] += 1
            return persist(mesh)

        monkeypatch.setattr(mm, "_persist_def", counted)
        t0 = time.perf_counter()
        out = await api._open_landing_channel(mm, "/w", "w1@main", "s29",
                                              found_in="claunch", join=True)
        took = time.perf_counter() - t0
        again = await api._open_landing_channel(mm, "/w", "w1@main", "s29",
                                                found_in="claunch", join=True)
        return mm, out, again, took, writes["n"]

    mm, out, again, took, writes = asyncio.run(run())
    assert out["connected"] is True and out.get("joined") is True, out
    assert mm.get("claunch").connected(out["handle"], "s29")
    assert took < BOUND, f"the join took {took:.2f}s"
    assert writes <= 4, f"{writes} roster writes for one join and one edge"
    # The second call finds the edge the first opened: no second join.
    assert again["connected"] is True and "joined" not in again, again
