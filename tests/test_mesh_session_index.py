"""``MeshManager.meshes_for_session`` answers from a session index
rebuilt only after a roster change (claunch-rdhhq).

The observer snapshot asks it for every session in the registry; the scan it
replaced sorted and walked every roster per call and held the event loop
1-14s on a live daemon. These tests pin that the index answers exactly what
the scan answered, and that every kind of roster change is seen at once.
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import List

from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import Member, Mesh, MeshManager, _Roster

from test_mesh_graph import _register_py_harness


def _scan(mm: MeshManager, session: str) -> List[dict]:
    """The implementation before claunch-rdhhq, kept as the reference."""
    out: List[dict] = []
    for mesh in mm.list():
        for handle in sorted(mesh.members):
            member = mesh.members[handle]
            if member.session == session and mm._is_local(mesh, member):
                out.append(
                    {
                        "mesh": mesh.name,
                        "handle": member.handle,
                        "role": member.role,
                        "subroles": list(member.subroles),
                        "roles": member.roles,
                        "auto_subroles": dict(member.auto_subroles),
                        "declined": list(member.declined),
                        "joined_at": member.joined_at,
                        "members": len(mesh.members),
                        **({"parent_channel": list(mesh.parent_channel)}
                           if mesh.parent_channel else {}),
                    }
                )
    return out


def _fleet(mm: MeshManager, *, meshes: int, members: int, sessions: int, seed: int = 7):
    """Register ``meshes`` meshes holding ``members`` rows in all, spread over
    ``sessions`` session names, some on another machine and some meshes
    mirrored -- without going through join, which would spawn nothing here
    but costs a persist per row."""
    rng = random.Random(seed)
    names = [f"s{i}" for i in range(sessions)]
    built = []
    for i in range(meshes):
        mesh = Mesh(f"m{i:02d}")
        if i % 7 == 3:
            mesh.parent_channel = ["a", "b"]
        built.append(mesh)
        mm._meshes[mesh.name] = mesh
    for j in range(members):
        mesh = built[rng.randrange(meshes)]
        session = rng.choice(names)
        machine = "elsewhere" if j % 11 == 0 else ""
        handle = f"h{j}-{session}"
        mesh.members[handle] = Member(handle, session, machine=machine,
                                      role="worker", subroles=["reviewer"] if j % 5 == 0 else ())
    return names


def test_the_index_answers_what_the_scan_answered(home, tmp_path):
    mm = MeshManager(SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True), root=tmp_path / "mesh")
    names = _fleet(mm, meshes=12, members=400, sessions=150)
    # A session with no row, and rows whose order across meshes matters.
    for name in names + ["nobody"]:
        assert mm.meshes_for_session(name) == _scan(mm, name), name
    # More than one row for some session, so the order is actually checked.
    assert max(len(_scan(mm, n)) for n in names) > 1


def test_every_roster_change_is_seen_by_the_next_call(home, tmp_path):
    mm = MeshManager(SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True), root=tmp_path / "mesh")
    names = _fleet(mm, meshes=4, members=40, sessions=10)
    s = names[0]
    mm.meshes_for_session(s)  # build the index
    m0 = mm.get("m00")

    def same():
        for n in names + ["new-session"]:
            assert mm.meshes_for_session(n) == _scan(mm, n), n

    m0.members["zz-new"] = Member("zz-new", "new-session")          # add a row
    same()
    m0.members.pop("zz-new")                                        # remove it
    same()
    m0.members["zz-new"] = Member("zz-new", "new-session")
    del m0.members["zz-new"]                                        # del
    same()
    m0.members.update({"zz-u": Member("zz-u", s)})                  # update
    same()
    m0.members.setdefault("zz-d", Member("zz-d", s))                # setdefault
    same()
    m0.members |= {"zz-o": Member("zz-o", s)}                       # |=
    same()
    m0.members = {h: m for h, m in m0.members.items() if h != "zz-o"}  # adopt
    assert isinstance(m0.members, _Roster)
    same()
    next(iter(m0.members.values())).session = "new-session"         # move a row
    same()
    mm.create("brand-new")                                          # mesh created
    mm.get("brand-new").members["solo"] = Member("solo", s)
    same()
    mm._drop_mesh("brand-new")                                      # mesh dropped
    same()
    m0.members.clear()                                              # emptied
    same()


def test_live_fields_need_no_invalidation(home, tmp_path):
    """Locality, role and roster size are read when asked, not indexed."""
    mm = MeshManager(SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True), root=tmp_path / "mesh")
    mesh = Mesh("m")
    mm._meshes["m"] = mesh
    mesh.members["a"] = Member("a", "s", role="worker")
    mesh.members["b"] = Member("b", "t")
    assert [r["handle"] for r in mm.meshes_for_session("s")] == ["a"]
    epoch = _Roster.epoch
    mesh.members["a"].machine = "elsewhere"
    mesh.members["a"].role = "reviewer"
    assert _Roster.epoch == epoch  # nothing bumped, and still right:
    assert mm.meshes_for_session("s") == _scan(mm, "s") == []
    mesh.members["a"].machine = ""
    assert mm.meshes_for_session("s") == _scan(mm, "s")
    assert mm.meshes_for_session("s")[0]["role"] == "reviewer"


def test_join_and_leave_through_the_manager(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        for s in ("s1", "s2"):
            mgr.create(SessionDef(name=s, harness="py", cwd=str(tmp_path)))
        mm.create("m")
        assert mm.meshes_for_session("s1") == []
        await mm.join("m", "s1", handle="lead1")
        assert [r["handle"] for r in mm.meshes_for_session("s1")] == ["lead1"]
        await mm.join("m", "s2", handle="worker2")
        assert mm.meshes_for_session("s1")[0]["members"] == 2
        mm.set_subroles("m", "worker2", add=["reviewer"])
        assert mm.meshes_for_session("s2")[0]["subroles"] == ["reviewer"]
        await mm.leave("m", "worker2")
        assert mm.meshes_for_session("s2") == []
        assert mm.meshes_for_session("s1") == _scan(mm, "s1")
        mm.delete("m")
        assert mm.meshes_for_session("s1") == []

    asyncio.run(run())


def test_a_registry_wide_pass_is_one_build(home, tmp_path):
    """The observer's shape: every session asked once over a fleet the size
    of the live one (62 meshes, ~3.8k members, ~4k sessions). The scan did
    ~240k sorts and ~15M comparisons per pass; the index does one build.
    The bound is loose (CI machines vary) but far below the scan's cost."""
    mm = MeshManager(SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True), root=tmp_path / "mesh")
    names = _fleet(mm, meshes=62, members=3800, sessions=4000)
    mm.meshes_for_session("warm")
    t = time.perf_counter()
    for n in names:
        mm.meshes_for_session(n)
    elapsed = time.perf_counter() - t
    assert elapsed < 0.25, elapsed


def test_a_wholesale_roster_replacement_is_a_tracked_roster(home, tmp_path):
    """Assigning a plain dict to ``Mesh.members`` -- what roster adoption,
    a guest's grant and a load from disk do -- stores a _Roster and bumps
    the epoch, so the index cannot keep the old roster's rows."""
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
        mm.create("m")
        await mm.join("m", "s1", handle="lead1")
        assert [r["handle"] for r in mm.meshes_for_session("s1")] == ["lead1"]
        mesh = mm.get("m")
        epoch = _Roster.epoch
        mesh.members = {"other": Member("other", "s2")}
        assert type(mesh.members) is _Roster and _Roster.epoch > epoch
        assert mm.meshes_for_session("s1") == []
        assert [r["handle"] for r in mm.meshes_for_session("s2")] == ["other"]
        mesh.members = {"lead1": Member("lead1", "s1")}
        mm._persist_def(mesh)
        # A manager loading the same directory starts from rosters it built
        # from disk; those are tracked too.
        again = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        again.load_all()
        loaded = again.get("m")
        assert type(loaded.members) is _Roster
        assert type(again._meshes) is _Roster
        assert [r["handle"] for r in again.meshes_for_session("s1")] == ["lead1"]
        loaded.members.pop("lead1")
        assert again.meshes_for_session("s1") == []

    asyncio.run(run())


def test_callers_get_copies(home, tmp_path):
    """Editing an answer changes neither the roster nor the next answer."""
    mm = MeshManager(SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True),
                     root=tmp_path / "mesh")
    mesh = Mesh("m")
    mesh.parent_channel = ["a", "b"]
    mm._meshes["m"] = mesh
    mesh.members["a"] = Member("a", "s", role="worker", subroles=["reviewer"],
                               auto_subroles={"reviewer": "why"}, declined=["merger"])
    first = mm.meshes_for_session("s")
    before = [dict(r) for r in first]
    first[0]["subroles"].append("x")
    first[0]["roles"].append("x")
    first[0]["auto_subroles"]["x"] = "y"
    first[0]["declined"].append("x")
    first[0]["parent_channel"].append("x")
    first[0]["mesh"] = "changed"
    first.append({"mesh": "extra"})
    second = mm.meshes_for_session("s")
    assert second == _scan(mm, "s")
    assert [r["mesh"] for r in second] == ["m"]
    assert second[0]["subroles"] == ["reviewer"]
    assert second[0]["auto_subroles"] == {"reviewer": "why"}
    assert second[0]["declined"] == ["merger"]
    assert second[0]["parent_channel"] == ["a", "b"]
    assert mesh.members["a"].subroles == ["reviewer"]
    assert mesh.parent_channel == ["a", "b"]
    assert len(before) == 1
