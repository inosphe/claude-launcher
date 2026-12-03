"""Secondary meshes on a create, and the unreached legs of the wiring.

``Plan.extra_meshes`` lets one request put a new session in several teams at
once (claunch-lrdva). The rules these tests pin are the ones the feature turns
on, and each of them is a decision rather than an implementation detail:

* a name this daemon does not know is refused **before** anything is built —
  it is a typo in a form, not a join that might work out;
* a join that fails for a reason only the join can decide does **not** refuse
  the session: the main membership is what the session was made for, and the
  caller is told which one did not land;
* what was joined is released again when the session fails to start, because
  the name goes straight back into circulation and the next session to take it
  would inherit a membership nobody asked for.

The last one is the easiest to get wrong in the direction that does not show
up in a test that only checks the happy path, so it is pinned by asserting on
``unwind`` directly rather than by watching a create fail.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from claude_launcher.daemon import onboard
from claude_launcher.daemon.mesh import MeshConflict, MeshError

# These tests read what a create arranged off its own answer (claunch-6qhv4).
pytestmark = pytest.mark.usefixtures("create_waits")


class _FakeMesh:
    def __init__(self, name: str) -> None:
        self.name = name
        self.members: dict = {}


class _FakeMeshManager:
    """Just enough of :class:`MeshManager` for ``_extra_meshes``, ``_join_extra``
    and ``unwind``: a roster to read names from, joins that can be made to
    fail per mesh, and a record of the leaves."""

    def __init__(self, names, *, fail=(), pending=()):
        self._meshes = {n: _FakeMesh(n) for n in names}
        self.fail = set(fail)
        self.pending = set(pending)
        self.joined: list = []
        self.left: list = []

    def list(self):
        return list(self._meshes.values())

    def get(self, name):
        if name not in self._meshes:
            raise MeshError(f"no mesh named {name!r}")
        return self._meshes[name]

    async def join(self, name, session, *, handle="", role="", subroles=()):
        if name in self.fail:
            raise MeshConflict(f"handle {handle!r} is already taken in mesh {name!r}")
        if name in self.pending:
            return {"pending": True, "request_id": "r1"}
        self.joined.append((name, session, handle, role))
        member = _FakeMember(handle or session, role)
        self._meshes[name].members[member.handle] = member
        return member

    async def leave(self, name, handle):
        self.left.append((name, handle))
        return _FakeMember(handle, "")


class _FakeMember:
    def __init__(self, handle, role):
        self.handle = handle
        self.role = role
        self.subroles = ()


# ── _extra_meshes: what the request asked for, read against the roster ──


def test_a_known_mesh_is_kept_in_the_order_given():
    mm = _FakeMeshManager(["main", "second", "third"])
    got = onboard._extra_meshes(
        {"meshes": ["third", "second"]}, "main", mm)
    assert got == ("third", "second")


def test_the_main_mesh_and_duplicates_are_dropped_not_refused():
    """A form can produce both without meaning anything: the main pick stays
    selected while the operator adds others, and a multi-select cannot send a
    duplicate but a hand-written body can."""
    mm = _FakeMeshManager(["main", "second"])
    assert onboard._extra_meshes(
        {"meshes": ["main", "second", "second"]}, "main", mm) == ("second",)


def test_the_no_mesh_token_means_nothing_extra():
    mm = _FakeMeshManager(["main", "second"])
    assert onboard._extra_meshes({"meshes": [onboard.NO_MESH]}, "main", mm) == ()


def test_an_unknown_name_is_refused_with_the_known_ones_named():
    """The same rule the main mesh follows: a typo is a 400, not a join that
    silently does nothing. The message lists what IS there so the caller can
    act on it."""
    mm = _FakeMeshManager(["main", "second"])
    with pytest.raises(onboard.OnboardError) as excinfo:
        onboard._extra_meshes({"meshes": ["secondd"]}, "main", mm)
    message = str(excinfo.value)
    assert "secondd" in message
    assert "main" in message and "second" in message


def test_meshes_without_a_main_mesh_is_refused():
    """There would be no team to take the handle, the role or the identity
    block from, so the answer is a refusal rather than a half-arrangement."""
    mm = _FakeMeshManager(["one", "two"])
    with pytest.raises(onboard.OnboardError) as excinfo:
        onboard._extra_meshes({"meshes": ["one"]}, "", mm)
    assert "main mesh" in str(excinfo.value)


def test_an_undecided_main_mesh_keeps_the_names_but_skips_that_refusal():
    """The check route reads a child body before the create has settled the
    main mesh (a child naming none inherits one), so it must not answer a
    refusal the create would not — while still catching a typo among the
    extras, which is the check that matters there."""
    mm = _FakeMeshManager(["main", "a"])
    assert onboard._extra_meshes(
        {"meshes": ["a"]}, "", mm, main_undecided=True) == ("a",)
    with pytest.raises(onboard.OnboardError):
        onboard._extra_meshes(
            {"meshes": ["typo"]}, "", mm, main_undecided=True)


def test_inherited_mesh_name_reads_the_parents_main_team_mesh():
    """What the check route settles with, and the one thing it must not do:
    `inherit_mesh`'s last branch OPENS a mesh and notifies the parent, so the
    read answers "" there and leaves the decision to the create."""
    mm = _FakeMeshManager(["team", "other"])
    mm.meshes_for_session = lambda name: (
        [{"mesh": "team", "handle": "h", "joined_at": "2026-01-01T00:00:00+00:00"}]
        if name == "p" else [])
    assert onboard.inherited_mesh_name("p", mm) == "team"
    # A parent in no team and with no ancestor in one: the create opens one,
    # and this answers nothing rather than guessing a name.
    assert onboard.inherited_mesh_name("lonely", mm) == ""


def test_a_comma_separated_string_is_read_like_a_list():
    """The CLI and a hand-typed body send one string; the form sends a list."""
    mm = _FakeMeshManager(["main", "a", "b"])
    assert onboard._extra_meshes({"meshes": "a,b"}, "main", mm) == ("a", "b")


def test_an_address_is_left_to_the_join():
    """``name@machine`` may pend on another operator, so nothing about it is
    certain here — it is not checked against this daemon's roster."""
    mm = _FakeMeshManager(["main"])
    assert onboard._extra_meshes({"meshes": ["far@other"]}, "main", mm) == ("far@other",)


# ── _join_extra: failures are warned, never fatal ──


def test_every_named_mesh_joins_under_the_main_handle():
    mm = _FakeMeshManager(["main", "second", "third"])
    plan = onboard.Plan(mesh="main", role="worker", extra_meshes=("second", "third"))
    main = {"ok": True, "handle": "w1"}
    out = asyncio.run(onboard._join_extra(plan, "w1", main, mesh_mgr=mm))
    assert [r["mesh"] for r in out] == ["second", "third"]
    assert all(r["ok"] for r in out)
    # The same handle in every team: a session answers to one name, which is
    # what member_for_session and the sender resolution assume.
    assert [j[2] for j in mm.joined] == ["w1", "w1"]
    assert [j[3] for j in mm.joined] == ["worker", "worker"]


def test_a_failed_join_is_reported_and_the_others_still_join():
    mm = _FakeMeshManager(["main", "second", "third"], fail=["second"])
    plan = onboard.Plan(mesh="main", role="worker", extra_meshes=("second", "third"))
    out = asyncio.run(onboard._join_extra(plan, "w1", {"ok": True, "handle": "w1"},
                                          mesh_mgr=mm))
    by_mesh = {r["mesh"]: r for r in out}
    assert by_mesh["second"]["ok"] is False
    assert "already taken" in by_mesh["second"]["error"]
    assert by_mesh["third"]["ok"] is True


def test_a_pending_remote_join_is_not_a_failure_but_is_not_ok_either():
    mm = _FakeMeshManager(["main", "far"], pending=["far"])
    plan = onboard.Plan(mesh="main", role="worker", extra_meshes=("far",))
    out = asyncio.run(onboard._join_extra(plan, "w1", {"ok": True, "handle": "w1"},
                                          mesh_mgr=mm))
    assert out[0]["ok"] is False
    assert out[0]["pending"] == {"pending": True, "request_id": "r1"}


def test_nothing_is_joined_when_the_main_join_did_not_happen():
    """There is no handle to join under, and the join would refuse with a
    message about a member that does not exist rather than about the thing
    that actually went wrong."""
    mm = _FakeMeshManager(["main", "second"])
    plan = onboard.Plan(mesh="main", extra_meshes=("second",))
    out = asyncio.run(onboard._join_extra(plan, "w1", {"ok": False, "error": "boom"},
                                          mesh_mgr=mm))
    assert out[0]["ok"] is False
    assert "main mesh join did not happen" in out[0]["error"]
    assert mm.joined == []


# ── the messages: one phrasing, wherever they travel ──


def test_extra_mesh_warnings_say_which_mesh_and_why():
    out = onboard.extra_mesh_warnings(
        [{"mesh": "second", "ok": False, "error": "handle 'w1' is already taken"}],
        "w1",
    )
    assert len(out) == 1
    assert "second" in out[0] and "already taken" in out[0]
    # And says what did happen, so the reader is not left wondering whether a
    # session exists at all.
    assert "created with its main mesh" in out[0]


def test_a_pending_join_reads_differently_from_a_failure():
    out = onboard.extra_mesh_warnings(
        [{"mesh": "far", "ok": False, "pending": {"pending": True}}], "w1")
    assert "PENDING" in out[0]
    assert "failed" not in out[0]


def test_joined_meshes_produce_no_warning():
    assert onboard.extra_mesh_warnings([{"mesh": "second", "ok": True}], "w1") == []


# ── unwind: what was joined is released when the session fails to start ──


def test_unwind_releases_the_extra_joins_as_well_as_the_main_one():
    """The name goes straight back into circulation on a failed create, so a
    membership left behind is inherited by whoever takes it next — the failure
    :func:`onboard.unwind` exists to prevent, now with a second leg."""
    mm = _FakeMeshManager(["main", "second"])
    report = {
        "mesh": {"ok": True, "mesh": "main", "handle": "w1"},
        "meshes_extra": [
            {"mesh": "second", "ok": True, "handle": "w1"},
            {"mesh": "third", "ok": False, "error": "nope"},
        ],
    }
    asyncio.run(onboard.unwind(report, name="w1", cwd="", mesh_mgr=mm))
    assert ("main", "w1") in mm.left
    assert ("second", "w1") in mm.left
    # A join that never happened leaves nothing behind, so it must not be
    # "left" — that call would raise on the real manager and log a warning
    # about a mesh the session was never in.
    assert all(name != "third" for name, _ in mm.left)


def test_unwind_without_extra_meshes_still_works():
    """The field is optional and an older report does not carry it."""
    mm = _FakeMeshManager(["main"])
    asyncio.run(onboard.unwind(
        {"mesh": {"ok": True, "mesh": "main", "handle": "w1"}},
        name="w1", cwd="", mesh_mgr=mm))
    assert mm.left == [("main", "w1")]


# ── the check route end to end: one answer, nothing created ──

#: A child harness that costs nothing to start — the route under test never
#: starts one, which is half of what is being proven.
_PY_CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)
_BEARER = {"Authorization": "Bearer sekrit"}


def _register_py_harness():
    from claude_launcher import lineage, profile, store

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", _PY_CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


async def _serve(mgr, mm):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_the_check_route_answers_without_creating_anything(home, tmp_path):
    """The point of step 1: the caller learns what the create would say, and
    no session, checkout or membership exists afterwards. A route that staged
    a session to check it would leave a directory behind for every form the
    operator thought better of, which is the litter the name counter exists to
    prevent."""
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mm.create("second")
            resp = await client.post("/api/sessions/check", headers=_BEARER, json={
                "name": "checked", "profile": "py", "cwd": str(tmp_path),
                "mesh": "team", "meshes": ["second"], "beads": False,
            })
            assert resp.status == 200, await resp.text()
            doc = await resp.json()
            assert doc["ok"] is True
            assert doc["name"] == "checked"
            # The secondary name was read against the roster and kept.
            assert doc["meshes"] == ["second"]
            # Nothing was created: no record, and the roster still holds only
            # the two meshes made above.
            assert "checked" not in [s.sdef.name for s in mgr.list()]
            assert doc["errors"] == []
            # This request starts no v2 run, so there is no landing to check.
            assert doc["landing"]["applicable"] is False

            # A name the roster does not hold is an ERROR here, because the
            # create refuses it — a check that graded it a warning would offer
            # "create anyway" over a request the very next call answers 400.
            resp = await client.post("/api/sessions/check", headers=_BEARER, json={
                "name": "checked2", "profile": "py", "cwd": str(tmp_path),
                "mesh": "team", "meshes": ["nope"], "beads": False,
            })
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["ok"] is False
            assert any("nope" in e for e in doc["errors"])

            # A child body naming `meshes` but no `mesh` inherits its parent's
            # team mesh in the create, so grading it here must not refuse it —
            # the price of a check that says no to a create that succeeds.
            from claude_launcher.daemon.harness import SessionDef

            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")
            resp = await client.post("/api/sessions/check", headers=_BEARER, json={
                "name": "kid", "parent": "lead", "cwd": str(tmp_path),
                "meshes": ["second"], "beads": False,
            })
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["errors"] == [], doc
            assert doc["meshes"] == ["second"]
            # ...while a typo among the extras is still caught.
            resp = await client.post("/api/sessions/check", headers=_BEARER, json={
                "name": "kid2", "parent": "lead", "cwd": str(tmp_path),
                "meshes": ["typo"], "beads": False,
            })
            doc = await resp.json()
            assert any("typo" in e for e in doc["errors"]), doc
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_create_answers_the_same_meshes_and_reports_join_failures(home, tmp_path):
    """Step 2 keeps the promise step 1 made: the same names join, and a join
    the roster refuses comes back as a warning rather than a refused create —
    the session is in its main mesh, which is what it was made for."""
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mm.create("second")
            # The handle the child will take is already taken in `second`, so
            # THAT join fails while the main one lands. The holder has to be a
            # real session of this daemon — the join refuses a name it cannot
            # find, which is not the conflict this test is about.
            mgr.create(SessionDef(name="holder", harness="py", cwd=str(tmp_path)))
            await mm.join("second", "holder", handle="onboarded")
            resp = await client.post("/api/sessions", headers=_BEARER, json={
                "name": "onboarded", "profile": "py", "cwd": str(tmp_path),
                "mesh": "team", "meshes": ["second"], "beads": False,
            })
            doc = await resp.json()
            assert resp.status == 201, doc
            joined = doc.get("meshes_extra") or []
            by_mesh = {r["mesh"]: r for r in joined}
            assert by_mesh["second"]["ok"] is False
            # The child exists and is in its main mesh — the failure was a
            # membership, not the session.
            assert by_mesh["second"].get("error")
            assert [s.sdef.name for s in mgr.list()
                    if s.sdef.name == "onboarded"]
            # And the caller is told, in the same `warnings` field a crossed
            # child cap uses.
            assert any("second" in w for w in doc.get("warnings") or [])
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_children_lists_the_meshes_a_spawn_could_add(home, tmp_path):
    """The agent-facing half of the form's picker: a caller choosing an extra
    mesh from ``children`` cannot pick one the create would refuse, because
    both read this daemon's roster. ``joined`` marks the teams the parent is
    already in, which is the usual reason to add one."""
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            mm.create("second")
            mm.create("idle")
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            await mm.join("team", "lead", handle="lead")

            resp = await client.get("/api/sessions/lead/children", headers=_BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            rows = {r["name"]: r for r in doc["meshes"]}
            assert set(rows) == {"team", "second", "idle"}
            assert rows["team"]["joined"] is True
            assert rows["team"]["handle"] == "lead"
            assert rows["second"]["joined"] is False
            assert rows["second"]["handle"] == ""
            # The parent's own memberships ride beside the candidate list, so
            # a caller that wants "the teams I am in" reads one field rather
            # than filtering this one.
            assert [m["mesh"] for m in doc["parent_meshes"]] == ["team"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
