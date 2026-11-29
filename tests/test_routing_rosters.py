"""tests/test_routing_rosters.py

The landing side and the question side of one worker read DIFFERENT mesh
rosters (claunch-eyz0s.1). This file pins that difference, and pins the one
rule the two sides do share: a member mirrored from another machine is never
a candidate, however its session name reads.

Both sides are driven here off ONE real ``MeshManager`` -- the same roster
document the daemon serves at ``GET /api/mesh`` -- so a change that makes the
two readers agree about who is in the mesh, or that lets a mirrored namesake
through on either side, fails here rather than in a night's routing.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from claude_launcher import daemon_client
from claude_launcher.cflow import model as v1
from claude_launcher.cflow import responders
from claude_launcher.daemon import landing_route
from claude_launcher.daemon.mesh import Member, MeshManager

#: The evidence shape ``pool`` reads its diagnosis from: a daemon that is up.
SERVING = {
    "state": "serving", "pid": None, "started_at": None, "probes": 0,
    "successes": 0, "budget": 0.0, "base_url": None, "lock_free": True,
}


class _Sessions:
    """The slice of ``SessionManager`` a mesh join and a roster read touch.

    A join also types a roster note into the other members' terminals
    (``MeshManager._tell``), so a session here has to accept a delivery. It
    records them instead, which is what lets a test say nothing was typed
    into anybody.
    """

    def __init__(self, names) -> None:
        self.names = set(names)
        self.delivered = []
        #: ``created_at`` per session; the Router orders leaders by it.
        self.created = {}

    def get(self, name):
        if name not in self.names:
            raise KeyError(name)
        sessions = self

        async def deliver(block):
            sessions.delivered.append((name, block))
            return True

        async def capture(n=200):
            return []

        return SimpleNamespace(
            exited=False, status=lambda: "idle", keyboard_busy=lambda: False,
            deliver=deliver, capture=capture,
            sdef=SimpleNamespace(parent=None, profile=None),
            created_at=self.created.get(name),
        )

    def ancestors(self, name):
        return []

    def direct_kin(self, a, b):
        return False


def _client(mm, names):
    """``GET /api/mesh`` answered with the real ``mesh_info`` of these meshes.

    ``responders.pool`` reads ``?view=picker`` since claunch-9ou8p; the
    daemon's projection of ``mesh_info`` keeps the keys the lookup reads, so
    both paths answer with the same documents here.
    """

    class _Client:
        def get(self, path, **kw):
            if path == "/api/mesh" or path.startswith("/api/mesh?view=picker"):
                return {"meshes": [mm.mesh_info(mm.get(n), state="all") for n in names]}
            return {"sessions": []}

        def post(self, path, body, **kw):
            return {}

        def patch(self, path, body=None, **kw):
            return {"enabled": True}

    return _Client()


def _serve(monkeypatch, mm, names, *, brief=False):
    """Point the question side at a roster holding only ``names``.

    ``brief=False`` is what keeps this a test of the readers: a join schedules
    a briefing into the member's terminal, and there is nobody to type into.
    """
    responders.forget_roster_cache()
    client = _client(mm, names)
    monkeypatch.setattr(responders.daemon_client, "connect", lambda: client)
    monkeypatch.setattr(responders.daemon_client, "connect_with_diagnosis",
                        lambda **kw: (client, dict(SERVING)))
    return client


async def _mesh(tmp_path, sessions, joins=()):
    """A real ``MeshManager`` with ``joins`` = ``[(mesh, session, handle, role)]``."""
    mm = MeshManager(_Sessions(sessions), settle=0.05, root=tmp_path / "mesh")
    mm.machine = ""
    for name in sorted({j[0] for j in joins}):
        mm.create(name)
    for mesh, session, handle, role in joins:
        await mm.join(mesh, session, handle=handle, role=role)
    return mm


def _holders(*taking):
    """A ``holders`` closure naming which sessions drive a landing queue."""
    def holders(name, repo):
        return [landing_route.Holder("/l", None, True)] if name in taking else []
    return holders


def _leaders(pool, scope=v1.SCOPE_ANY):
    found, why = pool.match(v1.Candidate(role="leader", scope=scope))
    return [r.handle for r in found], why


# --------------------------------------------------------------------------- #
# the difference this issue is about
# --------------------------------------------------------------------------- #
def test_the_landing_side_reads_a_mesh_the_question_side_cannot_see(
    tmp_path, monkeypatch
):
    """One worker in meshes A and B. The landing request goes to the leader of
    B; the question -- with the run pinned to A -- can only reach the leader of
    A. Neither answer is wrong: they are answering from different rosters."""
    monkeypatch.setattr(landing_route.cflow_landing, "common_dir", lambda c: "/repo")

    async def run():
        mm = await _mesh(tmp_path, {"w1", "q-leader", "l-leader"}, [
            ("A", "w1", "w1", "worker"), ("A", "q-leader", "q-leader", "leader"),
            ("B", "w1", "w1", "worker"), ("B", "l-leader", "l-leader", "leader"),
        ])
        assert [r["mesh"] for r in mm.meshes_for_session("w1")] == ["A", "B"]

        # landing: only B's leader drives a queue, and the landing side sees B
        found = landing_route.Router(mm.manager, mm, _holders("l-leader")) \
            .independent("/w", "w1")
        assert found.owner == "l-leader", found.why

        # question: the run is pinned to A, so B's leader is not even a member
        _serve(monkeypatch, mm, ["A"])
        pool = responders.pool(session="w1", mesh="A")
        assert pool.mesh == "A"
        assert sorted(pool.members) == ["q-leader"]
        assert _leaders(pool) == (["q-leader"], None)

        # ... and pinned to B it is the other leader, not both
        _serve(monkeypatch, mm, ["B"])
        assert _leaders(responders.pool(session="w1", mesh="B"))[0] == ["l-leader"]

    asyncio.run(run())


def test_a_second_mesh_makes_the_unpinned_question_ambiguous(tmp_path, monkeypatch):
    """The same worker, with no mesh named for the run: the question side
    refuses to choose, which is how joining one more mesh breaks asking."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "q-leader", "l-leader"}, [
            ("A", "w1", "w1", "worker"), ("A", "q-leader", "q-leader", "leader"),
            ("B", "w1", "w1", "worker"), ("B", "l-leader", "l-leader", "leader"),
        ])
        _serve(monkeypatch, mm, ["A", "B"])
        pool = responders.pool(session="w1")
        assert pool.ambiguous == ("A", "B")
        assert "several meshes (A, B)" in pool.problem
        # a setting, not a fact: the message names the command that settles it
        assert "claunch cflow2 mesh" in pool.problem
        assert not pool.unreadable
        # naming one is enough, and it does not route to the other's leader
        assert _leaders(responders.pool(session="w1", mesh="A"))[0] == ["q-leader"]

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the rule the two sides share: a mirrored namesake is nobody
# --------------------------------------------------------------------------- #
def test_the_question_side_refuses_a_leader_mirrored_from_another_machine(
    tmp_path, monkeypatch
):
    """A handle on a mirrored mesh can carry a session name from another
    machine. It matches the role and is wired, and is still not a candidate:
    answering writes this run's state, which lives on this machine."""

    async def run():
        mm = await _mesh(tmp_path, {"w1", "far"}, [("N", "w1", "w1", "worker")])
        mm.get("N").members["far-h"] = Member(
            "far-h", "far", machine="pcB", role="leader")
        await mm.set_member_link("N", "w1", "far-h", enabled=True)
        _serve(monkeypatch, mm, ["N"])
        pool = responders.pool(session="w1", mesh="N")
        assert pool.me == "w1"
        assert pool.members["far-h"].local is False
        assert "far-h" in pool.reachable         # wired, so not the miss
        asks, why = _leaders(pool)
        assert asks == []
        assert "far-h matched but cannot answer from here" in why
        assert "another daemon" in why

    asyncio.run(run())


def test_the_landing_side_refuses_a_leader_mirrored_from_another_machine(
    tmp_path, monkeypatch
):
    """The same member read by the landing side: refused, and the reason says
    it is another machine rather than that it has no queue."""
    monkeypatch.setattr(landing_route.cflow_landing, "common_dir", lambda c: "/repo")

    async def run():
        mm = await _mesh(tmp_path, {"w1", "far"}, [("N", "w1", "w1", "worker")])
        mm.get("N").members["far-h"] = Member(
            "far-h", "far", machine="pcB", role="leader")
        found = landing_route.Router(
            mm.manager, mm, _holders("far")).independent("/w", "w1")
        assert found.holder is None
        assert "leader 'far' is on another machine" in found.why
        # the namesake is not what failed -- it never reached the queue question
        assert "declares a landing queue" not in found.why.split("another machine")[0]

    asyncio.run(run())


def test_a_mirrored_namesake_is_not_the_asking_session_either(tmp_path, monkeypatch):
    """The other direction: a mesh whose only row carrying our session name is
    another machine's. The question side must not adopt that row as itself --
    reading it as "me" would route a question as somebody else's agent."""
    async def run():
        mm = await _mesh(tmp_path, {"w1"}, [])
        mm.create("N")
        mm.get("N").members["theirs"] = Member(
            "theirs", "w1", machine="pcB", role="leader")
        assert mm.meshes_for_session("w1") == []
        _serve(monkeypatch, mm, ["N"])
        pool = responders.pool(session="w1", mesh="N")
        assert pool.me == ""
        assert "not a member of mesh 'N'" in pool.problem

    asyncio.run(run())


def test_a_mirrored_namesake_does_not_put_the_session_in_that_mesh(tmp_path):
    """``meshes_for_session`` decides membership by locality, not by name. The
    landing side trusts it, so this is what keeps a namesake out of every
    landing candidate list before the role check ever runs."""

    async def run():
        mm = await _mesh(tmp_path, {"w1", "far"}, [("A", "w1", "w1", "worker")])
        # a mesh the worker has no row in except another machine's row that
        # happens to carry the same session name
        mm.create("Away")
        mm.get("Away").members["w1@pcB"] = Member("w1@pcB", "w1", machine="pcB")
        assert [r["mesh"] for r in mm.meshes_for_session("w1")] == ["A"]
        assert "Away" not in {r["mesh"] for r in mm.meshes_for_session("w1")}

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the wide pass: a leader the worker shares no roster with (claunch-t9rj8)
# --------------------------------------------------------------------------- #
#: The measured arrangement (claunch-6d3ih). The worker is a member of ``gds6``
#: only; the leader that integrates its repository is a member of ``claunch``
#: only and holds that repository's landing queue. Under the first pass alone
#: the two never meet, and every landing fell through to a person.
def _repo_holders(queues):
    """``session -> [(cwd, repo)]`` as a ``holders`` closure that filters on
    the repository it is asked for, the way the clocks' own closures do."""
    def holders(name, repo):
        return [landing_route.Holder(c, None, True, "v2")
                for c, r in queues.get(name, []) if repo is None or r == repo]
    return holders


def _router(mm, queues, monkeypatch, repos):
    monkeypatch.setattr(landing_route.cflow_landing, "common_dir",
                        lambda c: repos.get(c))
    return landing_route.Router(mm.manager, mm, _repo_holders(queues))


def _assert_found(found, owner="s29", repo_cwd="/claunch"):
    assert found.holder is not None, found.why
    assert found.owner == owner, (found.owner, found.why)
    assert found.holder.cwd == repo_cwd, found.holder
    assert found.undecidable is False


def test_a_worker_finds_a_leader_in_a_mesh_it_is_not_in(tmp_path, monkeypatch):
    """The 6d3ih situation, and the whole point of the wide pass: the worker
    is in ``gds6``, ``s29`` -- the session that actually holds the repository's
    queue -- is in ``claunch``, and the request goes to ``s29`` instead of
    falling through to a person."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "s29"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
        ])
        router = _router(mm, {"s29": [("/claunch", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/claunch": "/repo"})
        _assert_found(router.independent("/w", "w1"))
        # stacked reaches the same leader through its own walk
        found = router.stacked("/w", "w1")
        _assert_found(found)
        assert "no leader" not in found.why

    asyncio.run(run())


def test_the_target_says_which_mesh_it_was_read_in(tmp_path, monkeypatch):
    """``found_in`` is what tells a reader why a worker in ``gds6`` is being
    routed to a name that roster does not carry. It is set only when the
    mesh is not one of the worker's own -- a first-pass target leaves it
    empty, because its roster already explains it."""
    async def run():
        # no leader in the worker's own mesh, so the wide pass answers
        mm = await _mesh(tmp_path, {"w1", "s29"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
        ])
        router = _router(mm, {"s29": [("/claunch", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/claunch": "/repo"})
        wide = router.independent("/w", "w1")
        assert wide.owner == "s29" and wide.found_in == "claunch", (wide.owner, wide.found_in)

    asyncio.run(run())


def test_a_first_pass_target_leaves_found_in_empty(tmp_path, monkeypatch):
    """The mirror: a leader the worker shares a mesh with is explained by
    that roster, so nothing is filled in for it."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "lead"}, [
            ("gds6", "w1", "w1", "worker"),
            ("gds6", "lead", "lead", "leader"),
        ])
        router = _router(mm, {"lead": [("/g", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/g": "/repo"})
        found = router.independent("/w", "w1")
        assert found.owner == "lead" and found.found_in == "", found.found_in

    asyncio.run(run())


def test_the_wide_pass_refuses_a_leader_mirrored_from_another_machine(
    tmp_path, monkeypatch
):
    """Axis 2 of the specification, carried into the new pass. ``gds6`` also
    carries an ``s29``, and it is another daemon's session with the same
    name: the handle matches, the role matches, and it is still nobody. The
    coordinator was routed to it once already (2026-11-11)."""
    async def run():
        mm = await _mesh(tmp_path, {"w1"}, [("gds6", "w1", "w1", "worker")])
        mm.create("claunch")
        mm.get("claunch").members["s29"] = Member(
            "s29", "s29", machine="pcB", role="leader")
        router = _router(mm, {"s29": [("/claunch", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/claunch": "/repo"})
        found = router.independent("/w", "w1")
        assert found.holder is None and found.found_in == ""
        assert "another machine" in found.why, found.why
        assert found.undecidable is False, found.why

    asyncio.run(run())


def test_the_wide_pass_skips_a_leader_of_another_repository(tmp_path, monkeypatch):
    """Axis 3: the repository rule survives the widening, so ``gds6``'s own
    leader ``s15`` stays out of a claunch worker's candidates even though the
    wide pass no longer requires shared membership to consider it."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "s15"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s15", "s15", "leader"),
        ])
        router = _router(mm, {"s15": [("/gds6", "/repo/gds6")]}, monkeypatch,
                         {"/w": "/repo/claunch", "/gds6": "/repo/gds6"})
        found = router.independent("/w", "w1")
        assert found.holder is None and found.owner is None
        assert "leader 's15' in mesh 'claunch' takes landings for another repository" \
            in found.why, found.why
        assert found.undecidable is False, found.why

    asyncio.run(run())


def test_two_wide_candidates_go_to_the_first_activated_leader(tmp_path, monkeypatch):
    """Axis 4, in the new pass: two local leaders in two meshes both hold a
    queue for this repository. That is several meshes each with its own
    leader for one workspace -- not an error. The request goes to the leader
    activated first (session ``created_at``), even when its name sorts later
    (gds6-l9uv)."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "a29", "b29"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "a29", "a29", "leader"),
            ("ops", "b29", "b29", "leader"),
        ])
        mm.manager.created.update({"a29": "2026-11-22T09:00:00+00:00",
                                   "b29": "2026-11-22T08:00:00+00:00"})
        router = _router(mm, {"a29": [("/a", "/repo")], "b29": [("/b", "/repo")]},
                         monkeypatch, {"/w": "/repo", "/a": "/repo", "/b": "/repo"})
        found = router.independent("/w", "w1")
        assert found.owner == "b29", found.why
        assert found.holder is not None and found.holder.cwd == "/b"
        assert found.found_in == "ops"
        assert "ambiguous" not in found.why

    asyncio.run(run())


def test_leaders_with_the_same_activation_are_ordered_by_name(tmp_path, monkeypatch):
    """The tie-break, and the case of no stamp at all: by session name, so
    the answer does not change from one call to the next."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "a29", "b29"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "a29", "a29", "leader"),
            ("ops", "b29", "b29", "leader"),
        ])
        router = _router(mm, {"a29": [("/a", "/repo")], "b29": [("/b", "/repo")]},
                         monkeypatch, {"/w": "/repo", "/a": "/repo", "/b": "/repo"})
        assert router.independent("/w", "w1").owner == "a29"
        # A stamped leader comes before one with none.
        mm.manager.created["b29"] = "2026-11-22T08:00:00+00:00"
        assert router.independent("/w", "w1").owner == "b29"

    asyncio.run(run())


def test_no_wide_candidate_is_still_the_same_no_target(tmp_path, monkeypatch):
    """The control: nobody anywhere holds a queue, so the answer is the
    definite "nobody" it was before -- not undecidable, and not a guess."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "s29"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
        ])
        router = _router(mm, {}, monkeypatch, {"/w": "/repo", "/claunch": "/repo"})
        found = router.independent("/w", "w1")
        assert found.holder is None and found.owner is None
        assert found.undecidable is False, found.why
        assert "no run in this repository that declares a landing queue" in found.why

    asyncio.run(run())


def test_the_workers_own_mesh_is_asked_before_the_wide_pass(tmp_path, monkeypatch):
    """The widening is a fallback, not a replacement: a leader the worker
    already shares a mesh with takes the request even when another mesh
    carries a leader with a queue for the same repository."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "lead", "s29"}, [
            ("gds6", "w1", "w1", "worker"),
            ("gds6", "lead", "lead", "leader"),
            ("claunch", "s29", "s29", "leader"),
        ])
        router = _router(mm, {"lead": [("/g", "/repo")],
                              "s29": [("/claunch", "/repo")]},
                         monkeypatch, {"/w": "/repo", "/g": "/repo",
                                       "/claunch": "/repo"})
        found = router.independent("/w", "w1")
        assert found.owner == "lead" and found.found_in == "", (found.owner, found.found_in)

    asyncio.run(run())


def test_the_wide_pass_never_picks_a_leader_from_the_workers_own_mesh(
    tmp_path, monkeypatch
):
    """The ``own`` skip, measured on the arrangement that only it decides.

    A child of the worker that is a ``leader`` of the worker's *own* mesh,
    holding a queue for the worker's repository, is refused by the first
    pass for the relational reason ("neither a sibling nor a direct
    ancestor"). The wide pass must not then pick it up: its whole premise is
    a mesh the worker is **not** a member of, so a leader read in the
    worker's own roster there would make :attr:`Target.found_in` claim the
    worker's own mesh -- which its docstring says it never does.

    This is why the test cannot go through a mesh the worker is absent from:
    ``own`` is the only filter standing between the two answers. Delete
    ``if mname in own: continue`` and this answer becomes ``owner='kid'``,
    ``found_in='gds6'``.
    """
    async def run():
        mm = await _mesh(tmp_path, {"w1", "kid"}, [
            ("gds6", "w1", "w1", "worker"),
            ("gds6", "kid", "kid", "leader"),
        ])
        router = _router(mm, {"kid": [("/k", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/k": "/repo"})
        # the leader is the worker's child, which is what makes the first
        # pass refuse it on the relational rule rather than on role or queue
        router.parents["kid"] = "w1"
        found = router.independent("/w", "w1")
        assert found.holder is None and found.owner is None, (
            found.owner, found.found_in)
        assert found.found_in == "", found.found_in
        assert "neither a sibling nor a direct ancestor" in found.why, found.why
        assert found.undecidable is False, found.why

    asyncio.run(run())


def test_the_first_pass_does_not_ask_a_leader_it_already_refused(
    tmp_path, monkeypatch
):
    """``leader()``'s own ``tried`` skip -- the guard the wide pass cannot
    stand in for (claunch-vghu3).

    ``leader()`` is the first pass: it looks over the leaders of the meshes
    the worker is *in*, and skips one already asked and refused. ``wide()``
    has a ``tried`` skip of its own, but it is a different guard on a
    different pass -- the test above pins that one, and deleting this one
    left it green.

    The arrangement has to leave ``tried`` as the only thing that can refuse
    the leader, or the test measures something else instead:

    * ``p1`` is a leader of ``gds6``, the worker's own mesh, so it reaches
      ``leader()``'s candidate set at all -- a leader of a mesh the worker is
      not in never gets this far, and ``wide()`` is what would find it.
    * ``p1`` is ``w1``'s parent, so passing it in ``chain`` makes it a direct
      ancestor: the relation check that refuses everything else here accepts
      it, and only the ``tried`` skip is left.

    Both directions are asserted in one test on purpose. With only the
    refusal asserted, a test that stopped reaching ``:435`` at all -- because
    something earlier began refusing ``p1`` for another reason -- would stay
    green; here the same arrangement with ``tried`` empty must still find it.
    """
    async def run():
        mm = await _mesh(tmp_path, {"w1", "p1"}, [
            ("gds6", "w1", "w1", "worker"),
            ("gds6", "p1", "p1", "leader"),
        ])
        router = _router(mm, {"p1": [("/g", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/g": "/repo"})
        router.parents["w1"] = "p1"

        # Not tried: the direct ancestor takes it. Nothing else refuses it,
        # so an empty refusal here is the arrangement still reaching the skip.
        found, holder, why, found_in = router.leader(
            "w1", ["p1"], "/repo", tried=set())
        assert found == "p1", (found, why)
        assert holder is not None, why

        # Tried: this same leader is refused, and for the tried reason.
        found, holder, why, found_in = router.leader(
            "w1", ["p1"], "/repo", tried={"p1"})
        assert found is None, (found, why)
        assert holder is None, why
        assert why, "the refusal must say why"

    asyncio.run(run())


def test_the_wide_pass_does_not_revive_an_ancestor_it_already_refused(
    tmp_path, monkeypatch
):
    """The ``tried`` skip, measured where it is the only thing holding.

    ``tried`` is the set of ancestors the stacked walk already asked and
    refused. The wide pass must not route back to one of them -- it would
    undo the refusal it was called after.

    The ancestor here must be a leader of a mesh the worker is **not** in.
    An earlier version of this test put ``mid`` in the worker's own mesh,
    where ``own`` refused it first: the arrangement read as coverage of
    ``tried`` while deleting ``tried`` changed nothing (claunch-pxhe3). Only
    an ancestor outside the worker's meshes reaches the ``tried`` check.
    """
    async def run():
        mm = await _mesh(tmp_path, {"w1", "p1"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "p1", "p1", "leader"),
        ])
        router = _router(mm, {"p1": [("/claunch", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/claunch": "/repo"})
        # the ancestor is the worker's parent, so ``stacked`` puts it in
        # ``tried``; it is a leader elsewhere, so only ``tried`` can refuse it
        router.parents["w1"] = "p1"
        found = router.stacked("/w", "w1")
        assert found.holder is None and found.owner is None, (
            found.owner, found.found_in)
        assert found.found_in == "", found.found_in
        assert found.undecidable is False, found.why

    asyncio.run(run())


def test_the_wide_pass_reads_the_role_locally_before_it_looks_at_the_queue(
    tmp_path, monkeypatch
):
    """The locality rule is applied twice on the wide path, and the second
    one is the one that matters when the pass is entered directly: the role
    a mirror carries for another machine's namesake is not a role this
    daemon can route to, whichever mesh it is read in. Driven through
    ``merger`` with ``role_in`` so the check is measured on its own -- with
    both filters in place, removing either alone leaves the other covering
    for it, and a test that only goes through ``independent`` cannot tell
    which one was holding."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "s29"}, [("gds6", "w1", "w1", "worker")])
        mm.create("claunch")
        # the handle exists on this daemon, but ``claunch``'s row for it is
        # another machine's session
        mm.get("claunch").members["s29"] = Member(
            "s29", "s29", machine="pcB", role="leader")
        router = _router(mm, {"s29": [("/claunch", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/claunch": "/repo"})
        holder, why = router.merger("s29", "/repo", "w1", [], role_in="claunch")
        assert holder is None
        assert "no 'merger' role in mesh 'claunch'" in why, why

    asyncio.run(run())


def test_a_worker_in_no_mesh_says_so_rather_than_naming_an_empty_list(
    tmp_path, monkeypatch
):
    """The wide pass reaches the "nobody" branch through the same code that
    names the worker's meshes, and with no meshes there is no name to print.
    The answer keeps saying what it always said -- the API test pinned it
    once at the payload level, and the widening is what could have quietly
    turned it into ``no leader in mesh ``."""
    async def run():
        mm = await _mesh(tmp_path, {"w1"}, [])
        router = _router(mm, {}, monkeypatch, {"/w": "/repo"})
        found = router.independent("/w", "w1")
        assert found.holder is None
        assert found.why == "mesh leader: this session is in no mesh", found.why
        assert found.undecidable is False

    asyncio.run(run())


def test_the_push_detail_names_the_mesh_the_wide_target_came_from(
    tmp_path, monkeypatch
):
    """The journal half of ``found_in``, on the path that produces it.

    ``independent`` is how this repository's own case is reached (a worker
    with no merging parent, claunch-6d3ih) and it builds its Target with no
    ``passed`` and no ``demoted`` -- so if ``found_in`` only decorates an
    existing head, the journal says nothing about the one detour the request
    took. Measured: the gate printed ``found in mesh 'claunch'`` and the
    journal was empty. ``found_in`` starts the head here.
    """
    async def run():
        mm = await _mesh(tmp_path, {"w1", "s29"}, [
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
        ])
        router = _router(mm, {"s29": [("/claunch", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/claunch": "/repo"})
        note = router.independent("/w", "w1").note()
        assert "found in mesh 'claunch'" in note, note
        assert "not one of the worker's own" in note, note
        assert note.endswith(": "), note
        # stacked reaches the same leader as a demotion, and both facts ride
        stacked = router.stacked("/w", "w1").note()
        assert "found in mesh 'claunch'" in stacked, stacked
        assert "demoted to independent" in stacked, stacked

    asyncio.run(run())


def test_a_first_pass_targets_note_says_nothing_extra(tmp_path, monkeypatch):
    """The mirror, and why ``note()`` still may be empty: a leader the
    worker shares a mesh with took no detour, so there is nothing to explain.
    Without this, "empty note" would stop meaning "no detour" at all."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "lead"}, [
            ("gds6", "w1", "w1", "worker"),
            ("gds6", "lead", "lead", "leader"),
        ])
        router = _router(mm, {"lead": [("/g", "/repo")]}, monkeypatch,
                         {"/w": "/repo", "/g": "/repo"})
        found = router.independent("/w", "w1")
        assert found.owner == "lead" and found.found_in == ""
        assert found.note() == ""

    asyncio.run(run())
