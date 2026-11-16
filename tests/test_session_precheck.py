"""The landing precheck: what ``POST /api/sessions/check`` grades, and why.

The route exists so a create can be asked about *before* it is made
(claunch-lrdva), and its whole value is the split between the grades an
operator (or an agent) must treat differently:

* a **warning** is "the request is fine, and nobody would take this session's
  landing request" — creatable, and dismissible once seen. That silent failure
  is claunch-od1mx and claunch-yz8ns, where a reviewed PR went nowhere because
  the routing had no target and nothing said so.
* an **error** is "the walk could not be decided" — a mesh membership or a run
  slot that could not be read. That is not a session with no receiver, and it
  cannot be dismissed: acting on "nobody checked" as if it were "there is
  nobody" is the guess this grade exists to refuse.
* **nothing**, with a note — "the receiver exists and its queue is not live
  now". The restart window (claunch-prcea) and the mesh a create states for a
  child it has not made yet (``Router.worker_meshes``) both land here. A
  warning would tell an operator to expect a lost request; an error would make
  the create form refuse to create at all, because ``sessionPrecheck`` blocks
  on errors.

The tests drive :func:`onboard.landing_precheck` through a fake Router rather
than a live daemon, because the branch under test is the *classification*, and
the routing rules underneath it already have their own module
(``test_landing_route.py``). What must hold here is that each shape of
:class:`landing_route.Target` maps to exactly one grade.
"""

from __future__ import annotations

import pytest

from claude_launcher.daemon import landing_route, onboard


@pytest.fixture(autouse=True)
def _readable_git(monkeypatch):
    """A cwd whose repository reads as real.

    :func:`onboard.landing_precheck` refuses to walk a directory with no git,
    and that refusal is its own test — every other test wants past it."""
    from claude_launcher.cflow import landing as cflow_landing

    monkeypatch.setattr(cflow_landing, "common_dir", lambda cwd: "/repo/.git")


class _Router:
    """A Router whose ``stacked``/``independent`` answer is handed in, so the
    test states the Target shape it is classifying."""

    def __init__(self, target, *, raises=None):
        self.target = target
        self.raises = raises
        self.parents: dict = {}
        self.worker_meshes: dict = {}
        self.seen: list = []

    def stacked(self, cwd, scope):
        self.seen.append(("stacked", cwd, scope))
        if self.raises:
            raise self.raises
        return self.target

    def independent(self, cwd, scope, parent=None):
        self.seen.append(("independent", cwd, scope, parent))
        if self.raises:
            raise self.raises
        return self.target


def _precheck(monkeypatch, target, *, relation="independent", raises=None,
              parent="", body=None):
    router = _Router(target, raises=raises)
    monkeypatch.setattr(onboard, "_landing_target_router", lambda *a, **k: router)
    return onboard.landing_precheck(
        object(), object(), cwd="/w", name="w1", parent=parent,
        relation=relation, body=body), router


def _holder():
    return landing_route.Holder(cwd="/repo", run=None, main=True)


# ── the ordinary case: a receiver was resolved ──


def test_a_resolved_receiver_grades_nothing(monkeypatch):
    target = landing_route.Target(owner="s29", holder=_holder())
    out, _ = _precheck(monkeypatch, target)
    assert out["level"] == onboard.PRECHECK_NONE
    assert out["owner"] == "s29"
    assert onboard.precheck_message(out, "w1") == ""


def test_a_demoted_stacked_target_keeps_its_note(monkeypatch):
    """A stacked request demoted to the leader has a receiver, so it is not a
    warning — but the demotion is carried in the result, because it is the
    difference between the request going to a parent and going to a leader."""
    target = landing_route.Target(
        owner="s29", holder=_holder(),
        demoted=landing_route.demotion("s29", "this session has no parent session"))
    out, router = _precheck(monkeypatch, target, relation="stacked")
    assert out["level"] == onboard.PRECHECK_NONE
    assert "demoted" in out
    assert router.seen[0][0] == "stacked"


# ── the warning: nobody would take the request ──


def test_no_receiver_is_a_warning(monkeypatch):
    target = landing_route.Target(why="no direct ancestor can take the landing")
    out, _ = _precheck(monkeypatch, target)
    assert out["level"] == onboard.PRECHECK_WARNING
    assert out["owner"] is None
    message = onboard.precheck_message(out, "w1")
    assert "'w1'" in message
    # The message says the session is still creatable and names the failure it
    # is guarding against — an operator reading it has to know that carrying
    # on is allowed, and what will happen if they do.
    assert "claunch-od1mx" in message
    assert "still be created" in message


# ── the error: the walk could not be decided ──


def test_an_undecidable_walk_is_an_error_not_a_warning(monkeypatch):
    """``Target.undecidable`` means the walk stopped on a fact it could not
    establish. Grading that a warning would let a caller dismiss it, which is
    the one thing the grade exists to prevent."""
    target = landing_route.Target(
        why="the worker's mesh membership could not be read",
        undecidable=True)
    out, _ = _precheck(monkeypatch, target)
    assert out["level"] == onboard.PRECHECK_ERROR
    assert out["undecidable"] is True
    message = onboard.precheck_message(out, "w1")
    assert "could not be checked" in message
    assert "cannot be dismissed" in message


def test_a_walk_that_raises_is_an_error_rather_than_a_create_failure(monkeypatch):
    """The precheck sits on a create path: a Router that throws must not turn
    into a 500 on a request that was fine. It becomes the same undecidable
    error the walk itself would have produced."""
    out, _ = _precheck(monkeypatch, None, raises=RuntimeError("slot table corrupt"))
    assert out["level"] == onboard.PRECHECK_ERROR
    assert out["undecidable"] is True
    assert "slot table corrupt" in out["why"]


def test_a_directory_with_no_repository_is_an_error(monkeypatch):
    """The route would take a queue in any repository, and naming one is a
    guess about a repository the session is not in — so it is undecidable,
    not 'no receiver'."""
    from claude_launcher.cflow import landing as cflow_landing

    monkeypatch.setattr(cflow_landing, "common_dir", lambda cwd: None)
    out, router = _precheck(monkeypatch, landing_route.Target(owner="s29"))
    assert out["level"] == onboard.PRECHECK_ERROR
    assert "no git repository" in out["why"]
    # And the Router was never walked: there is nothing to walk it for.
    assert router.seen == []


# ── not applicable: a session that files no landing request ──


def test_a_session_with_no_relation_is_not_checked_at_all(monkeypatch):
    """A session that starts no v2 run (or a run declaring no relation) files
    no landing request. Checking it would warn about a queue it was never
    going to use, which an operator reads as a defect in the create."""
    out, router = _precheck(monkeypatch, landing_route.Target(why="none"), relation="")
    assert out["applicable"] is False
    assert out["level"] == onboard.PRECHECK_NONE
    assert router.seen == []
    assert onboard.precheck_message(out, "w1") == ""


def test_the_relation_of_a_start_input_is_read_off_the_body(monkeypatch):
    """A create that carries start inputs says which relation it will run
    under; a caller that has not built a plan passes the body."""
    target = landing_route.Target(owner="s29", holder=_holder())
    out, router = _precheck(
        monkeypatch, target, relation="",
        body={"cflow_inputs": {"relation": "stacked"}})
    assert out["applicable"] is True
    assert out["relation"] == "stacked"
    assert router.seen[0][0] == "stacked"


def test_an_unknown_relation_is_not_walked(monkeypatch):
    """Anything that is not one of the two declared relations means the
    session files no landing request — the Router would otherwise read it as
    independent by falling through."""
    out, router = _precheck(monkeypatch, landing_route.Target(owner="s29"),
                            relation="sideways")
    assert out["applicable"] is False
    assert router.seen == []


# ── the router is told the parent a child does not carry yet ──


def test_a_stated_parent_reaches_the_ancestor_walk(monkeypatch):
    """A spawn's child is not on the manager's roster at the join, so the
    parent the caller states is what the ancestor walk starts from
    (``Router.parents``). Without it a stacked child looks like a root."""
    target = landing_route.Target(owner="s29", holder=_holder())
    _, router = _precheck(monkeypatch, target, relation="stacked", parent="p")
    assert router.parents == {"w1": "p"}


# ── the mesh the create body states, which the roster cannot answer yet ──
#
# ``Router.parents`` above answers "who is this child's parent"; a child has
# the same problem with "which mesh is it in". It is not a member of any mesh
# until the create joins it, so ``meshes_for_session(child)`` is empty and
# ``merger_role`` reads that emptiness as "this session is in no mesh" --
# a definite answer about a fact nobody has established.
#
# Measured on the live daemon (2026-11-16, claunch-prcea):
#
#   {"parent":"s29","mesh":"claunch","cflow_inputs":{"relation":"stacked"}}
#     -> level: warning, why: "parent 's29' holds no 'merger' role in the
#        worker's mesh (no mesh)"
#   the same body with relation "independent"
#     -> level: none, owner: s29, found_in: claunch
#
# Same session, same stated mesh, opposite verdicts on one field.


def test_the_stated_mesh_reaches_the_worker_mesh_read(monkeypatch):
    """A create body that names its mesh is what the walk must read, exactly
    as a stated parent is (``Router.parents``). The child is not on the
    roster yet, so the roster cannot answer for it."""
    target = landing_route.Target(owner="s29", holder=_holder())
    _, router = _precheck(
        monkeypatch, target, relation="stacked", parent="p",
        body={"mesh": "claunch"})
    assert router.worker_meshes == {"w1": "claunch"}


def test_a_create_that_asks_for_no_mesh_states_that_to_the_worker_mesh_read(monkeypatch):
    """``mesh: '-'`` is the create saying "this session joins no team mesh".
    That is a definite answer and must reach the walk as one -- recorded as
    the empty string, which ``Router`` reads differently from "nobody said"
    (absent). The two must not collapse: a root session created with no mesh
    genuinely has nobody to take its request, which is the warning; a child
    the roster has not indexed has an unknown membership, which is the error.
    """
    target = landing_route.Target(owner="s29", holder=_holder())
    _, router = _precheck(monkeypatch, target, relation="stacked", body={"mesh": "-"})
    assert router.worker_meshes == {"w1": ""}, router.worker_meshes


def test_a_session_that_joins_no_mesh_is_a_definite_nobody(monkeypatch):
    """The other side of that: with ``NO_MESH`` stated, ``merger_role``
    answers "no mesh" instead of deferring to ``blind``."""
    from claude_launcher.daemon import landing_route as lr

    class _Mgr:
        def get(self, name):
            raise KeyError(name)

    class _Mesh:
        members: dict = {}

        def meshes_for_session(self, scope):
            return []

        def get(self, name):
            raise KeyError(name)

        def is_local_member(self, mesh, m):
            return True

    blind: list = []
    router = lr.Router(_Mgr(), _Mesh(), lambda s, r: [])
    router.worker_meshes["w1"] = ""
    why = router.merger_role("w1", "p1", blind)
    assert blind == [], f"a stated no-mesh was flagged undecidable: {blind}"
    assert "no mesh" in why


def test_a_child_with_no_mesh_on_the_roster_is_not_a_definite_nobody(monkeypatch):
    """The branch the measurement above landed on. With the child's mesh
    unknown -- not on the roster, and the body named none -- the walk has
    established nothing about its membership, so "in no mesh" is not an
    answer it can give.

    ``blind`` is the channel: a reason recorded there becomes
    ``Target.undecidable``, which the precheck grades an ERROR (not
    dismissible), and this is the grade that matters because the caller
    would otherwise be told a definite "nobody will take it"."""
    from claude_launcher.daemon import landing_route as lr

    class _EmptyRoster:
        def meshes_for_session(self, scope):
            return []

        def get(self, name):
            raise KeyError(name)

    class _Mgr:
        def get(self, name):
            raise KeyError(name)

    blind: list = []
    why = lr.Router(_Mgr(), _EmptyRoster(), lambda s, r: []).merger_role(
        "w1", "p1", blind)
    assert blind, f"empty roster was read as a definite answer: {why!r}"


def test_the_check_route_grades_the_body_the_create_would_use(monkeypatch):
    """The create settles a child's inherited mesh before it checks anything;
    the check route must grade that same body.

    ``h_sessions_check`` builds ``checked_body`` precisely so a child that
    inherits its parent's mesh is not refused, and grades the secondary
    ``meshes`` off it. Passing the raw ``body`` on to the landing precheck
    would grade the one field this fix reads as "nobody said" -- so a child
    that inherits its mesh would come back an undismissible ERROR, and the
    create form would refuse to create it.
    """
    import asyncio
    from types import SimpleNamespace

    from claude_launcher.daemon import api

    seen: dict = {}

    def _precheck(manager, mesh_mgr, *, cwd, name, parent, relation, body):
        seen["body"] = body
        return {"applicable": False, "level": onboard.PRECHECK_NONE, "why": "",
                "owner": None, "undecidable": False, "passed": [], "demoted": "",
                "found_in": "", "deferred": ""}

    class _Mgr:
        def settle_name(self, name, parent=None):
            return name or "kid"

        def get(self, name):
            return SimpleNamespace(sdef=SimpleNamespace(cwd="/w"))

    monkeypatch.setattr(onboard, "landing_precheck", _precheck)
    monkeypatch.setattr(onboard, "inherited_mesh_name", lambda parent, mm: "team")
    monkeypatch.setattr(onboard, "_extra_meshes", lambda body, main, mm, **k: ())

    class _Req:
        app = {"manager": _Mgr(), "mesh": object()}
        headers: dict = {}

        async def json(self):
            return {"name": "kid", "parent": "p", "cwd": "/w", "profile": "py"}

    asyncio.run(api.h_sessions_check(_Req()))
    assert seen["body"].get("mesh") == "team", (
        f"the check graded a body without the inherited mesh: {seen['body']!r}")


def test_a_live_session_in_no_mesh_is_still_a_definite_nobody():
    """The other side of the blind branch, and the one that keeps the fix from
    swallowing real warnings.

    An empty membership means two things. For a session the manager knows, it
    is authoritative — that session is in no mesh, and its landing request has
    nobody to take it. For a name the manager cannot answer for (a child the
    create has not made yet) it is silence. Only the second goes to ``blind``.
    """
    from claude_launcher.daemon import landing_route as lr

    class _Known:
        exited = False
        held_at = None
        sdef = None

    class _Mgr:
        def get(self, name):
            return _Known()  # this session exists

    class _EmptyRoster:
        def meshes_for_session(self, scope):
            return []

        def get(self, name):
            raise KeyError(name)

        def is_local_member(self, mesh, m):
            return True

    blind: list = []
    why = lr.Router(_Mgr(), _EmptyRoster(), lambda s, r: []).merger_role(
        "w1", "w1", blind)
    assert blind == [], f"a live session in no mesh was called undecidable: {blind}"
    assert "no mesh" in why


def test_a_stated_mesh_is_read_in_the_first_pass_not_the_wide_one(monkeypatch):
    """The stated mesh must be where the role and the leader are read, not
    only where ``merger_role`` looks.

    Measuring this on the live daemon showed the second face of the same
    defect: with the rosters' reading of the child empty, :meth:`Router.leader`
    skipped the first pass and the **wide** pass found the child's own leader,
    reporting ``found in mesh 'claunch' (not one of the worker's own)`` --
    a detour note for the one mesh the create had just named.
    """
    from claude_launcher.cflow import landing as cflow_landing
    from claude_launcher.daemon import landing_route as lr

    class _Member:
        def __init__(self, session, roles):
            self.session = session
            self.roles = tuple(roles)

    class _Mesh:
        name = "claunch"
        members = {"l": _Member("lead", ("leader",))}

    class _MeshMgr:
        def meshes_for_session(self, scope):
            return []  # a child the create has not joined yet

        def get(self, name):
            return _Mesh()

        def is_local_member(self, mesh, m):
            return True

        def list(self):
            return [_Mesh()]

    class _Leader:
        exited = False
        held_at = None
        sdef = None

    class _Mgr:
        def get(self, name):
            if name == "lead":
                return _Leader()
            raise KeyError(name)

    monkeypatch.setattr(cflow_landing, "common_dir", lambda c: "/repo")
    holder = lr.Holder(cwd="/repo", run=None, main=True)
    router = lr.Router(_Mgr(), _MeshMgr(), lambda s, r: [holder])
    router.worker_meshes["w1"] = "claunch"
    target = router.independent("/repo", "w1")
    assert target.owner == "lead", (target.owner, target.why)
    assert target.found_in == "", (
        f"the create's own mesh was reported as a detour: {target.found_in!r}")


def test_a_child_whose_stated_mesh_has_no_merger_is_still_a_warning(monkeypatch):
    """The mirror: the mesh IS known (the body stated it, or the roster read
    it) and it holds nobody who can merge. That is the definite "nobody" a
    person must see, and it stays a warning -- the fix must not turn every
    unreadable case into a deferral and vice versa."""
    class _EmptyMesh:
        members: dict = {}

    class _StatedMesh:
        def meshes_for_session(self, scope):
            return [{"mesh": "m", "handle": "w", "role": "worker"}]

        def get(self, name):
            return _EmptyMesh()

        def is_local_member(self, mesh, m):
            return True

    class _Mgr:
        def get(self, name):
            raise KeyError(name)

    blind: list = []
    why = landing_route.Router(_Mgr(), _StatedMesh(), lambda s, r: []).merger_role(
        "w1", "p1", blind)
    assert blind == [], f"a readable mesh was flagged blind: {blind}"
    assert "holds no 'merger' role" in why


# ── the restart window: a run slot that has not stood up yet ──
#
# A daemon restart restores the sessions before it restores their runs. In
# that window a leader is live, is in the right mesh, and drives a run that
# is not `running`/`waiting` yet -- `done` from the round before, or not
# started. ``holders()`` counts only live statuses, so it answers [].
#
# Measured on the live daemon (2026-11-16), same body twice:
#
#   21:00  level: warning  "leader 's29' in mesh 'claunch' has no run in this
#                           repository that declares a landing queue"
#   21:03  level: none     owner: s29, found_in: claunch
#
# Between them only `s29`'s leader run stood up (20261116-120224-110d4e,
# `.cflow2/runs/s29@main/journal.jsonl`). The user's own report is that this
# happens more right after a restart (thread th-7e99fd).
#
# The three answers a walk can give are distinct and must not collapse:
#
#   nobody  -- the slots were read and none declares a landing queue. A
#              warning: the operator should know before creating.
#   unknown -- a slot could not be read at all. An error: not dismissible.
#   not yet -- a slot declares a landing queue and is simply not live now
#              (the restart window). Neither of the above: there IS a
#              receiver, it has not stood up.
#
# "not yet" must not be graded an error. The create form blocks on errors
# (`sessionPrecheck` writes them to #create-error and stops), so grading the
# window an error would refuse to create sessions for as long as a leader sat
# between rounds -- strictly worse than the false warning this issue is about.


def test_a_leader_whose_slot_is_not_live_is_not_a_definite_nobody():
    """The measured branch. The leader holds the role, its mesh reads, and
    its only landing slot is `done` (or absent because the restart has not
    got to it): ``holders`` answers [] for a reason other than "no queue".

    The walk records that on ``deferred``, which the precheck grades as a
    plain pass with a note -- not a warning, not an error.
    """
    from claude_launcher.daemon import landing_route as lr

    class _Leader:
        exited = False
        held_at = None
        sdef = None

    class _Mgr:
        def get(self, name):
            if name == "s29":
                return _Leader()
            raise KeyError(name)

    class _Member:
        session = "s29"
        roles = ("leader",)

    class _Mesh:
        members: dict = {"l": _Member()}

        def meshes_for_session(self, scope):
            return [{"mesh": "claunch", "handle": "w", "role": "worker"}]

        def get(self, name):
            return _Mesh()

        def is_local_member(self, mesh, m):
            return True

    # The role reads fine; every live slot is gone. The slot reader knows a
    # landing-declaring run exists, and that it is not live.
    def _holders(session, repo):
        return []

    def _slots(session, repo):
        return [("/repo", "s29@main", "done")]

    deferred: list = []
    merged: list = []
    holder, why = lr.Router(_Mgr(), _Mesh(), _holders, slots=_slots).merger(
        "s29", "/repo", "w1", merged, deferred=deferred)
    assert holder is None
    assert merged == [], f"the window was flagged undecidable: {merged}"
    assert deferred, f"an idle slot was read as a definite 'holds no queue': {why!r}"


def test_this_repositorys_idle_slot_outranks_another_repositorys_queue(monkeypatch):
    """Ordering inside :meth:`Router.merger`.

    A leader can hold a queue in another repository *and* an idle slot in
    this one. Checking "elsewhere" first turned that into the definite
    ``takes landings for another repository`` -- but the slot here is the one
    that will take this request once it stands up, so the window has to be
    read first. Only a caller that can postpone (``deferred``) needs this;
    the push keeps the old order, which is why the check is inside
    ``deferred is not None``.
    """
    from claude_launcher.cflow import landing as cflow_landing
    from claude_launcher.daemon import landing_route as lr

    class _Leader:
        exited = False
        held_at = None
        sdef = None

    class _Mgr:
        def get(self, name):
            if name == "s29":
                return _Leader()
            raise KeyError(name)

    class _Member:
        session = "s29"
        roles = ("leader",)

    class _Mesh:
        members: dict = {"l": _Member()}

        def meshes_for_session(self, scope):
            return [{"mesh": "claunch"}]

        def get(self, name):
            return _Mesh()

        def is_local_member(self, mesh, m):
            return True

    # No live queue anywhere; an idle landing slot in /repo, the worker's
    # repository; and a live queue in another repository (found by asking
    # holders for None).
    def _holders(session, repo):
        if repo is None:
            return [lr.Holder(cwd="/other", run=None, main=True)]
        return []

    def _slots(session, repo):
        return [("/repo", "s29@main", "done")] if repo == "/repo" else []

    monkeypatch.setattr(cflow_landing, "common_dir",
                        lambda c: "/repo" if c == "/repo" else "/other")
    deferred: list = []
    _, why = lr.Router(_Mgr(), _Mesh(), _holders, slots=_slots).merger(
        "s29", "/repo", "w1", [], deferred=deferred)
    assert deferred, f"the idle slot here was read as 'another repository': {why!r}"
    assert "another repository" not in why, why

def test_a_wide_leader_in_the_restart_window_is_not_a_plain_refusal(monkeypatch):
    """The wide pass is the second place a window gets lost.

    ``Router.wide`` reaches a leader the worker shares no mesh with, and that
    is exactly the arrangement a cross-mesh leader sits in. Its ``deferred``
    has to be threaded from :meth:`Router.leader` down to
    :meth:`Router.merger`, or a wide candidate that is merely between rounds
    reads as ``has no run in this repository that declares a landing queue``
    -- the definite answer -- and the note never reaches the caller.
    """
    from claude_launcher.cflow import landing as cflow_landing
    from claude_launcher.daemon import landing_route as lr

    class _Leader:
        exited = False
        held_at = None
        sdef = None

    class _Mgr:
        def get(self, name):
            if name == "s15":
                return _Leader()
            raise KeyError(name)

    class _Member:
        session = "s15"
        roles = ("leader",)

    class _Other:
        name = "main"
        members: dict = {"l": _Member()}

    class _WorkerMesh:
        name = "gds6"
        members: dict = {}

    class _MeshMgr:
        def meshes_for_session(self, scope):
            return [{"mesh": "gds6"}]

        def get(self, name):
            return _WorkerMesh() if name == "gds6" else _Other()

        def is_local_member(self, mesh, m):
            return True

        def list(self):
            return [_WorkerMesh(), _Other()]

    monkeypatch.setattr(cflow_landing, "common_dir", lambda c: "/repo")
    slots = lambda s, r: [("/repo", "s15@main", "done")]  # noqa: E731
    deferred: list = []
    _, _, why, _ = lr.Router(_Mgr(), _MeshMgr(), lambda s, r: [], slots=slots).leader(
        "w1", [], "/repo", tried=set(), deferred=deferred)
    assert deferred, f"the wide window was a plain refusal: {why!r}"
    assert "has no run in this repository" not in why, why


def test_a_deferred_walk_grades_a_pass_not_a_warning(monkeypatch):
    """Grading. ``Target.deferred`` reaches the precheck as ``PRECHECK_NONE``
    with the reason carried beside it: nothing for the operator to dismiss,
    and nothing that blocks the create."""
    target = landing_route.Target(
        why="leader 's29' has no run in this repository that declares a landing queue",
        deferred="leader 's29' declares a landing queue in /repo but its run is 'done'")
    out, _ = _precheck(monkeypatch, target)
    assert out["level"] == onboard.PRECHECK_NONE
    assert out["deferred"]
    assert onboard.precheck_message(out, "w1") == ""


def test_a_slot_that_never_declared_landing_is_still_a_warning(monkeypatch):
    """The mirror: the reader looked and the slot does not declare landing at
    all. That is the definite 'nobody' and it stays the warning the operator
    must see -- the fix must not swallow real ones."""
    from claude_launcher.daemon import landing_route as lr

    class _Leader:
        exited = False
        held_at = None
        sdef = None

    class _Mgr:
        def get(self, name):
            if name == "s29":
                return _Leader()
            raise KeyError(name)

    class _Member:
        session = "s29"
        roles = ("leader",)

    class _Mesh:
        members: dict = {"l": _Member()}

        def meshes_for_session(self, scope):
            return [{"mesh": "claunch", "handle": "w", "role": "worker"}]

        def get(self, name):
            return _Mesh()

        def is_local_member(self, mesh, m):
            return True

    merged: list = []
    deferred: list = []
    holder, _ = lr.Router(
        _Mgr(), _Mesh(), lambda s, r: [], slots=lambda s, r: []).merger(
            "s29", "/repo", "w1", merged, deferred=deferred)
    assert holder is None
    assert deferred == [] and merged == []
