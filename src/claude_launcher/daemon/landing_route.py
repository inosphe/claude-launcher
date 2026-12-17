"""Who takes a worker's landing request: the rule both trigger clocks share.

A worker's ``enqueue-landing`` (v1 :class:`.cflow_clock.TriggerClock`, v2
:mod:`.cflow2_triggers`) files its request on the landing queue of a session
that can merge. Which session that is, is decided here once:

* **stacked** (v1 always; v2 ``parent:landing``) -- the parent, then each
  direct ancestor above it: the nearest one that can merge. With none, the
  mesh leader (below).
* **independent** (v2 ``leader:landing``) -- the mesh leader only.

A stacked walk that ends on the mesh leader's queue -- the session has no
parent, no direct ancestor can merge, or the ancestor that merges is itself
the mesh leader -- is the independent route reached from the other side, and
says so: :attr:`Target.demoted` carries the reason, and :meth:`Target.note`
puts it in the push detail the run's journal keeps (claunch-0ka8c). The walk
itself is unchanged by that: a leader that cannot take this repository is
still no target, exactly as it is for an independent request.

The mesh leader is found in two passes.

First, a ``leader``-role member of a mesh the worker is in, taken only when it
is one of the worker's direct ancestors or a sibling (the same parent; two
sessions with no parent count as siblings) of the worker or of one of those
ancestors -- so a leader beside a parent that cannot merge (a free-role root
with no workflow) takes the request (claunch-g0ttr). Never a child, a cousin or
a sibling's child.

Second, when the first pass names nobody, **any** ``leader``-role member of
this daemon that drives a landing queue in the worker's repository, read from
every mesh this daemon holds -- the worker's own meshes included, so a mesh it
is not a member of is not a blind spot (claunch-t9rj8). This pass exists
because the ship and the roster do not always agree: a worker joined to one
mesh and the leader that integrates its repository in another never meet under
the first pass, and the request fell through to a person on every landing
(measured on claunch-6d3ih: worker in ``gds6``, leader ``s29`` in ``claunch``
holding that repository's queue). The sibling-or-ancestor rule above is the
first pass's, and it is not applied here: what makes a wide candidate the right
one is the queue it holds for this repository, not where it sits in the tree.
Locality and the repository rule are applied to it unchanged, and two
candidates are the same skip as two in the first pass -- a union that guessed
would be worse than no answer.

The repository rule is what keeps this from being a widening of the wrong
kind: a leader of another repository (gds6's ``s15`` beside a claunch worker)
is passed over by name in both passes.

A caller that asks *before* creating a session needs one more answer than a
push does: **"the receiver exists and its queue is not live now."** A daemon
restores its sessions before their runs, so in that window a leader that is
live, in the right mesh and the right repository still reads as holding no
queue -- the false "nobody would take this" an operator saw most often right
after a restart (claunch-prcea). :attr:`Router.slots` is the wider read that
tells them apart, and :attr:`Target.deferred` carries the reason for a caller
that can wait. A push passes ``slots`` too (claunch-az237.6): a deferred
target makes ``cflow2_triggers.push_landing`` return a ``Deferred`` reason, and
the trigger clock tries the push again later instead of completing it as
skipped.

A session *can merge* when it is live, holds the ``merger`` role in a mesh the
target's role was read in -- the worker's, for the first pass; the candidate's
own, for the second (a ``leader`` is taken as holding it; roles are mesh
membership, so that is where they are read -- claunch-lhgfx) -- and drives, in
a checkout of the worker's own repository, a run that holds a landing queue.
One whose queues are all in other repositories is skipped with those
repositories named (claunch-u7nu3).
With no mesh manager at all (a daemon or test without one) the role is not
checked. When it drives
several, one is picked without asking: a main run first, whatever its order,
then the first in order (``holders`` hands them over sorted).

The clocks differ only in what a holder is (a v1 ``landing_queue:`` run, a v2
``landing`` collection, or either), so they pass ``holders``; everything
returned is a reason string or a holder, nothing here raises.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..cflow import landing as cflow_landing


@dataclass(frozen=True)
class Holder:
    """One run of a session that holds a landing queue."""

    cwd: str
    #: The run's name in its slot: a v1 sub run's name or a v2 scope; None
    #: for a v1 main run.
    run: Optional[str]
    main: bool
    version: str = "v1"


#: ``holders(session, repo)``: the runs ``session`` drives in a checkout of
#: ``repo`` that hold a landing queue, in order. ``repo`` is None when the
#: worker's checkout has no readable git (its request then fails on the tip
#: it cannot read, not here): no checkout is filtered out.
HoldersFn = Callable[[str, Optional[str]], List[Holder]]

#: ``slots(session, repo)``: every run slot of ``session`` in a checkout of
#: ``repo`` that declares a landing queue, **live or not**, as
#: ``(cwd, run, status)``, in order. :data:`HoldersFn` answers the narrower
#: question "which of them can take a push right now"; this one answers "does
#: such a run exist at all", which is what tells a restart window
#: (:attr:`Target.deferred`) from a session that holds no queue
#: (claunch-prcea).
SlotsFn = Callable[[str, Optional[str]], List[Tuple[str, Optional[str], str]]]

#: The role a session must hold (in the worker's mesh) to take a landing
#: request, and the role that always counts as holding it.
MERGER = "merger"
LEADER = "leader"

#: How many ancestors a walk looks through (a cycle or a runaway chain ends).
MAX_HOPS = 8


def pick(holders: Sequence[Holder]) -> Optional[Holder]:
    """A main run first, whatever its order; then the first in order."""
    for h in holders:
        if h.main:
            return h
    return holders[0] if holders else None


def demotion(leader: str, reason: str) -> str:
    """The sentence a demoted stacked request carries (claunch-0ka8c)."""
    return (f"stacked demoted to independent: {reason}, so the request goes to "
            f"mesh leader {leader!r}'s landing queue")


@dataclass
class Target:
    """Where the request goes, or why nowhere."""

    owner: Optional[str] = None
    holder: Optional[Holder] = None
    why: str = ""
    #: Each session passed over on the way, and why (for the trigger detail).
    passed: Tuple[str, ...] = ()
    #: ``why`` is "this could not be read", not "there is nobody": the walk
    #: stopped on a fact it could not establish (a mesh membership, a run
    #: slot). A push reads it as one more skip reason, but a caller that
    #: *asks before* pushing -- the landing-target probe -- must not read it
    #: as the answer "no target", because acting on that would ask a person
    #: to re-route a request nobody had shown to be unroutable. Defaulted, so
    #: every existing caller keeps its meaning.
    undecidable: bool = False
    #: Why a receiver that *does* exist has not stood up yet, else empty
    #: (claunch-prcea). The restart window is the case: a daemon brings its
    #: sessions back before it brings their runs back, so a leader that is
    #: live, in the right mesh and the right repository still has a slot in
    #: ``done`` and ``holders()`` -- which counts only ``running``/``waiting``
    #: -- answers []. That is neither "nobody takes it" (a warning) nor "this
    #: could not be read" (:attr:`undecidable`, an error the create refuses
    #: on): the slot was read, it declares a landing queue, and it is simply
    #: not live now.
    #:
    #: A caller that *acts* on this -- the push -- treats it as no target,
    #: exactly as before, because a push has no later to wait for. The
    #: precheck, which asks before a create, grades it a pass with the note:
    #: the operator creates the session they meant to, and the note says the
    #: receiver is between rounds rather than missing.
    deferred: str = ""
    #: Why a ``stacked`` request lands on the mesh leader's queue as an
    #: ``independent`` one would (no parent, no ancestor that can merge, or
    #: the merging ancestor is the leader), else empty. Only set with a
    #: holder: a demotion that found nobody is the plain "no target".
    demoted: str = ""
    #: The mesh the target's ``leader`` role was read in, when that mesh is
    #: not one the worker is a member of; else empty. Only the wide pass sets
    #: it (claunch-t9rj8), and it is here because that pass is the one
    #: arrangement where the target's roster and the worker's are different
    #: meshes -- a reader looking at ``owner='s29'`` beside a worker in
    #: ``gds6`` alone otherwise has no way to see where that name came from.
    #: ``docs/cflow-v2.md``'s "라우팅 명부" section is where the two rosters
    #: are written down (claunch-eyz0s.1); this carries the one case that
    #: difference decides.
    found_in: str = ""
    #: The mesh leader came from the Router's record of its last answer
    #: (:class:`.landing_route_cache.RouteCache`, claunch-9hb8z.1) after the
    #: record was checked, rather than from a search. For logs and tests;
    #: every other field reads as the search would have answered.
    from_record: bool = False

    def note(self) -> str:
        """``"[found in mesh '<m>' (not one of the worker's own); ][<demoted>;
        ]<passed>; fell back to 'X' at <cwd>: "`` when there is something to
        say, else empty.

        ``found_in`` is the first thing worth saying, not a decoration on a
        detour someone else created (claunch-t9rj8): a target whose role was
        read in a mesh the worker is not in **is** the detour, and the main
        path that produces one -- ``independent``, with no parent and nothing
        passed over -- has no other head to hang it on. Measured on this
        repository's own arrangement: with ``head and self.found_in`` the
        gate said ``found in mesh 'claunch'`` and the journal said nothing.

        A target with no ``found_in`` and nothing passed over still leaves
        this empty, which is the plain "no detour" note every earlier caller
        reads.
        """
        if self.holder is None:
            return ""
        head = ""
        if self.passed:
            head = f"{'; '.join(self.passed)}; fell back to {self.owner!r} at {self.holder.cwd}"
        if self.demoted:
            head = f"{self.demoted}; {head}" if head else self.demoted
        if self.found_in:
            where = f"found in mesh {self.found_in!r} (not one of the worker's own)"
            head = f"{where}; {head}" if head else where
        return f"{head}: " if head else ""


class Router:
    def __init__(self, manager: Any, mesh: Any, holders: HoldersFn,
                 slots: Optional[SlotsFn] = None,
                 route_cache: Any = None) -> None:
        self.manager = manager
        self.mesh = mesh
        self.holders = holders
        #: ``slots(session, repo)``: every run slot of ``session`` in ``repo``
        #: that declares a landing queue, live or not, as
        #: ``(cwd, run, status)``. It is what separates "this session holds no
        #: queue" from "its queue has not stood up yet" when :attr:`holders`
        #: -- which counts live runs only -- answers nothing
        #: (:attr:`Target.deferred`, claunch-prcea). Optional: a caller that
        #: omits it keeps the old reading, and every walk-rule test does.
        self.slots = slots
        #: Parents stated by the caller for a session the manager cannot yet
        #: answer for (a child being onboarded, claunch-u7nu3).
        self.parents: Dict[str, str] = {}
        #: The mesh a caller states for a session the roster cannot answer for
        #: yet -- a spawn's child is not a member of any mesh until the create
        #: joins it, so ``meshes_for_session(child)`` is empty and
        #: :meth:`merger_role` would read that emptiness as "this session is in
        #: no mesh" (claunch-prcea). Same shape and same reason as
        #: :attr:`parents`: the create's own body says which mesh it will join.
        #: An **empty value** is the caller stating the other definite answer,
        #: ``NO_MESH``: a session that joins no team mesh. Absent means nobody
        #: said, which is the case that must not be read as either.
        self.worker_meshes: Dict[str, str] = {}
        #: Where :meth:`leader` records the leader it found and reads it back
        #: on the next ask (:class:`.landing_route_cache.RouteCache`,
        #: claunch-9hb8z.1). None searches every time, as before.
        self.route_cache = route_cache
        #: Whether the last :meth:`leader` answer came from the record.
        self.from_record = False

    def _session(self, name: str) -> Any:
        try:
            return self.manager.get(name)
        except Exception:
            return None

    def parent_of(self, name: Optional[str]) -> Optional[str]:
        if not name:
            return None
        if name in self.parents:
            return self.parents[name] or None
        session = self._session(name)
        return getattr(getattr(session, "sdef", None), "parent", None) or None

    def ancestors(self, scope: str) -> List[str]:
        """The parent first, then upward, as far as sessions are known."""
        out: List[str] = []
        name = self.parent_of(scope)
        while name and name != scope and name not in out and len(out) < MAX_HOPS:
            out.append(name)
            name = self.parent_of(name)
        return out

    def _role_here(self, mname: str, name: str,
                   blind: Optional[List[str]] = None) -> str:
        """Why ``name`` holds no ``merger`` role in mesh ``mname`` itself, or
        empty when it does. The wide pass's reading of the role: one named
        mesh, not the worker's whole membership (see :meth:`merger`).

        Same locality rule as :meth:`merger_role` -- a handle a mirrored mesh
        carries for another machine's session of the same name speaks for
        nobody.
        """
        if self.mesh is None:
            return ""
        try:
            mesh = self.mesh.get(mname)
        except Exception:
            if blind is not None:
                blind.append(f"mesh {mname!r} could not be read for {name!r}")
            return f"holds a role in mesh {mname!r} that could not be read"
        for m in mesh.members.values():
            if m.session != name or not self.mesh.is_local_member(mesh, m):
                continue
            if MERGER in m.roles or LEADER in m.roles:
                return ""
        return f"holds no {MERGER!r} role in mesh {mname!r}"

    def merger_role(self, scope: str, name: str,
                    blind: Optional[List[str]] = None) -> str:
        """Why ``name`` holds no ``merger`` role where ``scope`` (the worker)
        can see it, or empty when it does. A ``leader`` counts as one.

        ``blind`` collects the reasons this could not be *read* rather than
        found absent; the caller turns a non-empty list into
        :attr:`Target.undecidable`. Collected through an argument rather
        than matched out of the returned sentence, so rewording a reason
        cannot silently reclassify a blind walk as a definite "nobody".

        The mesh set is the worker's own membership, with one substitution:
        a caller that stated the worker's mesh (:attr:`worker_meshes`) wins,
        because a session about to be created is in no mesh yet and the empty
        membership is not the answer "it is in no mesh" (claunch-prcea).

        An empty set with nothing stated is the other half of that: the
        roster has not said the session is in no mesh, it has said nothing
        about a session it cannot index yet. That goes to ``blind``.
        """
        if self.mesh is None:
            return ""
        stated = self.worker_meshes.get(scope)
        if stated:
            meshes = [stated]
        elif scope in self.worker_meshes:
            # The caller stated that the worker joins no mesh. That IS the
            # answer "it is in no mesh", and it is the definite one: a root
            # created with ``NO_MESH`` files its landing request and has
            # nobody to take it, which is the warning an operator must see.
            # Distinct from the empty roster below, where nobody stated it.
            return ("holds no 'merger' role in the worker's mesh (no mesh)")
        else:
            try:
                meshes = sorted({m["mesh"] for m in self.mesh.meshes_for_session(scope)})
            except Exception:
                if blind is not None:
                    blind.append(f"the worker's mesh membership could not be read ({scope!r})")
                return "holds a role that could not be read (the worker's mesh membership)"
            if not meshes:
                # An empty membership means two different things, and only the
                # roster can say which. For a session the manager knows, it is
                # authoritative: that session IS in no mesh, and its landing
                # request has nobody to take it -- the definite answer.
                # For a name the manager cannot answer for (a child the create
                # has not made yet) the roster has said nothing, and reading
                # that silence as "in no mesh" is the false warning this
                # issue is about (claunch-prcea).
                if self._session(scope) is not None:
                    return "holds no 'merger' role in the worker's mesh (no mesh)"
                if blind is not None:
                    blind.append(
                        f"the mesh of {scope!r} is not on the roster and none was "
                        "stated, so where its merger role would be read is unknown")
                return ("holds a role that could not be read (the worker is in no "
                        "mesh this roster can name)")
        for mname in meshes:
            try:
                mesh = self.mesh.get(mname)
            except Exception:
                # A mesh this daemon cannot read may be where the role lives,
                # so a walk that only failed here has not answered "nobody".
                if blind is not None:
                    blind.append(f"mesh {mname!r} could not be read for {name!r}")
                continue
            for m in mesh.members.values():
                # A handle on a mirrored mesh can carry the same session name
                # for a session on another machine; only this daemon's own
                # member speaks for ``name``.
                if m.session != name or not self.mesh.is_local_member(mesh, m):
                    continue
                if MERGER in m.roles or LEADER in m.roles:
                    return ""
        where = ", ".join(repr(n) for n in meshes) or "no mesh"
        return f"holds no {MERGER!r} role in the worker's mesh ({where})"

    def is_leader(self, scope: str, name: str) -> bool:
        """Whether ``name`` holds the ``leader`` role in a mesh ``scope`` is
        in. Only labels a target already chosen (:attr:`Target.demoted`), so
        a roster that cannot be read is just "not shown to be the leader"."""
        if self.mesh is None:
            return False
        try:
            for mname in sorted({m["mesh"] for m in self.mesh.meshes_for_session(scope)}):
                mesh = self.mesh.get(mname)
                for m in mesh.members.values():
                    if (m.session == name and LEADER in m.roles
                            and self.mesh.is_local_member(mesh, m)):
                        return True
        except Exception:  # noqa: BLE001 - a label, not a routing fact
            return False
        return False

    def merger(self, name: str, repo: Optional[str], scope: str = "",
               blind: Optional[List[str]] = None,
               role_in: Optional[str] = None,
               deferred: Optional[List[str]] = None,
               ) -> Tuple[Optional[Holder], str]:
        """(holder, why): the run of ``name`` the request goes on, or why
        ``name`` cannot merge. ``scope`` is the worker whose meshes the
        ``merger`` role is read in, and ``blind`` collects what could not be
        read (see :meth:`merger_role`).

        ``role_in`` names the mesh the role is read in instead -- the wide
        pass (:meth:`wide`) found its candidate as a member of a mesh the
        worker may not be in, so asking :meth:`merger_role` (which reads the
        worker's meshes) would pass over the very leader it just found.
        Everything after the role is the same in both passes: a live
        session, a queue run in this repository.

        ``deferred`` collects "a queue exists here, it is just not live now"
        -- the restart window (:attr:`Target.deferred`, claunch-prcea). It
        is a separate channel from ``blind`` because the two are graded
        differently: ``blind`` becomes an error the create refuses on,
        ``deferred`` a pass with a note. Only a walk given :attr:`slots` can
        fill it; without one the old reading stands.
        """
        session = self._session(name)
        if session is None:
            return None, "is not a session of this daemon"
        if getattr(session, "exited", False) and not getattr(session, "held_at", None):
            # A held session is asleep, not gone (Session.held_at): its runs
            # and their queues stay, the push is a write to its slot, and the
            # clock wakes the driver when the queue's window opens
            # (claunch-5l35i). Refusing it routed a request away from an idle
            # leader as if it had ended (claunch-1brxe).
            return None, "has exited"
        why = (self._role_here(role_in, name, blind) if role_in is not None
               else self.merger_role(scope, name, blind))
        if why:
            return None, why
        try:
            found = self.holders(name, repo)
        except Exception as exc:  # noqa: BLE001 - an unreadable slot is no holder
            if blind is not None:
                blind.append(f"the run slots of {name!r} could not be read ({exc})")
            return None, f"has runs that could not be read ({exc})"
        holder = pick(found)
        if holder is None:
            # This repository's own idle slot first: a queue here that is
            # merely not live yet will take this request once it stands up,
            # so reporting "another repository" ahead of it would turn a
            # restart window into a definite refusal whenever the leader
            # also holds a queue elsewhere (claunch-prcea). Only a caller
            # that can postpone -- one that passed ``deferred`` -- reads it
            # that way; the push has no later, so it keeps its old order and
            # only sees the note when there is nowhere else to point.
            note = self._not_live_yet(name, repo)
            if note and deferred is not None:
                deferred.append(note)
                return None, note
            elsewhere = self._elsewhere(name, repo)
            if elsewhere:
                return None, elsewhere
            if note:
                return None, note
            return None, "has no run in this repository that declares a landing queue"
        return holder, ""

    def _not_live_yet(self, name: str, repo: Optional[str]) -> str:
        """Why ``name``'s landing queue exists but has not stood up, or empty.

        :attr:`holders` answers with live runs only, so a session between
        rounds -- or one whose run the boot has not restored yet -- reads
        exactly like a session that holds no queue. :attr:`slots` is the
        wider read that tells them apart: a slot declaring ``landing`` in a
        checkout of ``repo`` that exists and is not live.
        """
        if self.slots is None:
            return ""
        try:
            found = self.slots(name, repo)
        except Exception:  # noqa: BLE001 - the plain reason stands
            return ""
        idle = [s for s in found if s[2] not in ("running", "waiting")]
        if not idle:
            return ""
        cwd, run, status = idle[0]
        where = f"run {run!r}" if run else "its run"
        return (f"declares a landing queue at {cwd} but {where} is {status!r}, "
                "not running -- the receiver exists, its queue is not live now")

    def _elsewhere(self, name: str, repo: Optional[str]) -> str:
        """Why ``name`` is the landing queue of another repository, or empty.

        A leader that integrates one repository is no target for a worker of
        another (claunch-u7nu3: a gds6 worker routed to the claunch leader);
        naming the repositories it does hold tells the reader that apart from
        a leader that has no queue at all."""
        if repo is None:
            return ""
        try:
            found = self.holders(name, None)
        except Exception:  # noqa: BLE001 - the plain reason stands
            return ""
        others = sorted({cflow_landing.common_dir_cached(h.cwd) or h.cwd for h in found} - {repo})
        if not others:
            return ""
        return (f"takes landings for another repository ({', '.join(others)}), "
                f"not the worker's ({repo})")

    def stacked(self, cwd: str, scope: str) -> Target:
        """The nearest direct ancestor that can merge, else the mesh leader.

        A walk whose only near miss is a receiver that has not stood up yet
        (the restart window) still answers "no target" -- a push has no later
        to wait for -- but carries the reason on :attr:`Target.deferred`, so
        a caller that asks *before* creating can grade it a pass instead of
        the warning an absent receiver earns (claunch-prcea).
        """
        repo = cflow_landing.common_dir(cwd)
        passed: List[str] = []
        blind: List[str] = []
        deferred: List[str] = []
        chain = self.ancestors(scope)
        if not chain:
            passed.append("this session has no parent session")
        for depth, name in enumerate(chain):
            holder, why = self.merger(name, repo, scope, blind, deferred=deferred)
            if holder is not None:
                demoted = ""
                if self.is_leader(scope, name):
                    who = "parent" if depth == 0 else "ancestor"
                    demoted = demotion(name, f"{who} {name!r} is the mesh leader")
                return Target(name, holder, passed=tuple(passed), demoted=demoted)
            passed.append(f"{'parent' if depth == 0 else 'ancestor'} {name!r} {why}")
        owner, holder, why, found_in = self.leader(scope, chain, repo,
                                                   tried=set(chain), blind=blind,
                                                   deferred=deferred, relation="stacked")
        if holder is not None:
            reason = ("this session has no parent session" if not chain
                      else "no direct ancestor can take the landing")
            return Target(owner, holder, passed=tuple(passed),
                          demoted=demotion(str(owner), reason), found_in=found_in,
                          from_record=self.from_record)
        return Target(why="; ".join(passed + [f"mesh leader fallback: {why}"]),
                      passed=tuple(passed), undecidable=bool(blind),
                      deferred="; ".join(deferred))

    def independent(self, cwd: str, scope: str, parent: Optional[str] = None) -> Target:
        """The mesh leader only (a sibling or a direct ancestor). ``parent``
        states ``scope``'s parent when the session record may not carry it
        yet (the spawn that wires a child to its leader).

        :attr:`Target.deferred` is filled the way :meth:`stacked` fills it."""
        if parent is not None:
            self.parents[scope] = parent
        repo = cflow_landing.common_dir(cwd)
        blind: List[str] = []
        deferred: List[str] = []
        owner, holder, why, found_in = self.leader(scope, self.ancestors(scope), repo,
                                                   tried=set(), blind=blind,
                                                   deferred=deferred, relation="independent")
        if holder is None:
            return Target(why=f"mesh leader: {why}", undecidable=bool(blind),
                          deferred="; ".join(deferred))
        return Target(owner, holder, found_in=found_in, from_record=self.from_record)

    def leader(self, scope: str, chain: Sequence[str], repo: Optional[str], *,
               tried: set, blind: Optional[List[str]] = None,
               deferred: Optional[List[str]] = None,
               relation: str = "",
               ) -> Tuple[Optional[str], Optional[Holder], str, str]:
        """(leader, holder, why, found_in) of the one mesh leader that takes
        the request. ``found_in`` is the mesh the target was read in when
        that is not one of the worker's own (:attr:`Target.found_in`), else
        empty.

        Only a direct ancestor of ``scope`` (``chain``) or a sibling of
        ``scope`` or of one of those ancestors (a known session); one
        already asked (``tried``) is not asked again. That is the first pass,
        over the worker's own meshes. A walk that finds nobody there goes on
        to :meth:`wide`. ``blind`` collects what could not be read, as in
        :meth:`merger_role`.

        With a :attr:`route_cache` and a ``relation`` (``stacked`` /
        ``independent``), the answer is first looked up in the record of the
        last search for the same ``(repo, relation, mesh set)`` and used when
        :meth:`_from_record` finds it still holds -- neither pass runs then,
        and :attr:`from_record` says so. Otherwise both passes run and their
        answer rewrites the record: a leader found is written, a definite
        "nobody" (nothing ``blind``) deletes it, a blind walk leaves it
        (claunch-9hb8z.1).
        """
        self.from_record = False
        if self.mesh is None:
            return None, None, "no mesh to look for a leader in", ""
        stated = self.worker_meshes.get(scope)
        if stated:
            # The create said which mesh the session will be in; the roster
            # cannot answer for a session it has not indexed yet, and reading
            # that emptiness here sent a stated-mesh child to the wide pass,
            # which found its own leader and reported it as one "not of the
            # worker's own" (claunch-prcea). Same substitution as
            # :meth:`merger_role`.
            names = [stated]
        elif scope in self.worker_meshes:
            # The caller stated ``NO_MESH``: there is no roster to look for a
            # leader in, and that is an answer (no target), not a blind walk.
            return None, None, "this session joins no mesh", ""
        else:
            try:
                names = sorted({m["mesh"] for m in self.mesh.meshes_for_session(scope)})
            except Exception:
                if blind is not None:
                    blind.append(
                        f"the worker's mesh membership could not be read ({scope!r})")
                return None, None, "the worker's mesh membership could not be read", ""
        cache = self.route_cache if relation and repo else None
        if cache is None:
            return self._search(scope, chain, repo, names, tried, blind, deferred)
        key = (str(repo), relation, tuple(names))
        try:
            hit = self._from_record(cache.get(key), scope, chain, repo, names, tried)
        except Exception:  # noqa: BLE001 - a record is an optimisation
            hit = None
        if hit is not None:
            self.from_record = True
            return hit
        own_blind: List[str] = [] if blind is None else blind
        result = self._search(scope, chain, repo, names, tried, own_blind, deferred)
        lead, holder, _why, found_in = result
        try:
            if holder is not None:
                roster = self.roster_print(names, wide=bool(found_in))
                if roster:
                    cache.put(key, leader=str(lead), holder=holder,
                              found_in=found_in, roster=roster)
            elif not own_blind:
                # A definite "nobody"; a blind walk (Target.undecidable) keeps it.
                cache.drop(key)
        except Exception:  # noqa: BLE001 - a record is an optimisation
            pass
        return result

    def _search(self, scope: str, chain: Sequence[str], repo: Optional[str],
                names: Sequence[str], tried: set, blind: Optional[List[str]],
                deferred: Optional[List[str]],
                ) -> Tuple[Optional[str], Optional[Holder], str, str]:
        """Both passes of :meth:`leader` over the worker's meshes ``names``."""
        leaders: Dict[str, tuple] = {}
        for mname in names:
            try:
                mesh = self.mesh.get(mname)
            except Exception:
                if blind is not None:
                    blind.append(f"mesh {mname!r} could not be read for its leaders")
                continue
            for _, m in sorted(mesh.members.items()):
                if LEADER in m.roles and m.session != scope:
                    leaders.setdefault(m.session, (mesh, m))
        eligible: List[Tuple[str, Holder]] = []
        refused: List[str] = []
        for lead, (mesh, member) in sorted(leaders.items()):
            why = self.first_pass_refusal(scope, chain, tried, lead, mesh, member)
            if why:
                refused.append(why)
                continue
            holder, why = self.merger(lead, repo, scope, blind, deferred=deferred)
            if holder is None:
                refused.append(f"leader {lead!r} {why}")
                continue
            eligible.append((lead, holder))
        if eligible:
            # Several meshes may each have a leader for the same repository.
            # That is a normal topology, not an error (gds6-l9uv, user
            # instruction): the request goes to the leader that was activated
            # first, as :meth:`first_activated` orders them.
            lead = self.first_activated([l for l, _ in eligible])
            return lead, dict(eligible)[lead], "", ""
        # The worker's own meshes have answered "nobody", and the relational
        # rule above is theirs: a leader the worker shares no roster with has
        # no sibling-or-ancestor question to answer, so the second pass does
        # not ask it (claunch-t9rj8). Named as a fallback in the reason the
        # callers already print, next to the first pass's refusals.
        wide, wide_refused = self.wide(scope, names, repo, tried, blind,
                                       deferred=deferred)
        why = quiet_join(refused)
        if wide:
            by_lead = {lead: (holder, mname) for lead, holder, mname in wide}
            lead = self.first_activated(list(by_lead))
            holder, mname = by_lead[lead]
            return lead, holder, why, mname
        if not refused and not wide_refused:
            why = (f"no leader in mesh {', '.join(repr(n) for n in names)}" if names
                   else "this session is in no mesh")
        return None, None, quiet_join([why] + wide_refused), ""

    def first_pass_refusal(self, scope: str, chain: Sequence[str], tried: set,
                           lead: str, mesh: Any, member: Any) -> str:
        """Why the first pass does not ask leader ``lead`` (``member`` of
        ``mesh``) to merge, or empty when it does: not one already asked
        (``tried``), local, a session of this daemon, and a direct ancestor of
        ``scope`` or a sibling of it or of one of its ancestors.

        One function for the search and for the check of a recorded answer
        (:meth:`_from_record`), so the two cannot read the rule differently.
        """
        if lead in tried:
            return f"leader {lead!r} is a direct ancestor that cannot merge"
        if not self.mesh.is_local_member(mesh, member):
            return f"leader {lead!r} is on another machine"
        if self._session(lead) is None:
            return f"leader {lead!r} is not a session of this daemon"
        # The parent each lead may share to count as a sibling: the worker's,
        # and each known ancestor's -- a leader beside a parent that cannot
        # merge (a free-role root, claunch-g0ttr) takes the request too.
        sibling_of = {scope: self.parent_of(scope)}
        for name in chain:
            if self._session(name) is not None:
                sibling_of[name] = self.parent_of(name)
        lead_parent = self.parent_of(lead)
        if lead not in chain and not any(
            lead != name and lead_parent == parent for name, parent in sibling_of.items()
        ):
            return (f"leader {lead!r} is neither a sibling nor a direct ancestor of {scope!r} "
                    "or of one of its ancestors")
        return ""

    def roster_print(self, names: Sequence[str], *, wide: bool) -> str:
        """A digest of every ``leader``-role member that could change the
        answer of :meth:`leader`: ``(mesh, session, local, created_at)`` for
        the worker's meshes ``names`` -- or, for an answer of the wide pass,
        every mesh this daemon holds, since that pass orders all their
        leaders. ``created_at`` is :meth:`first_activated`'s key, so a leader
        re-created under the same name changes the print. Empty when a roster
        could not be read: such a print matches nothing (claunch-9hb8z.1).
        """
        try:
            if wide:
                lister = getattr(self.mesh, "list", None)
                meshes = list(lister()) if lister is not None else []
                if lister is None:
                    meshes = [self.mesh.get(n) for n in names]
            else:
                meshes = [self.mesh.get(n) for n in names]
            rows = []
            for mesh in meshes:
                mname = str(getattr(mesh, "name", "") or "")
                for _, m in sorted(mesh.members.items()):
                    if LEADER not in m.roles:
                        continue
                    stamp = str(getattr(self._session(m.session), "created_at", "") or "")
                    rows.append([mname, m.session,
                                 bool(self.mesh.is_local_member(mesh, m)), stamp])
        except Exception:  # noqa: BLE001 - an unreadable roster checks nothing
            return ""
        rows.sort()
        return hashlib.sha1(json.dumps(rows).encode("utf-8")).hexdigest()

    def _from_record(self, rec: Optional[Dict[str, Any]], scope: str,
                     chain: Sequence[str], repo: Optional[str],
                     names: Sequence[str], tried: set,
                     ) -> Optional[Tuple[Optional[str], Optional[Holder], str, str]]:
        """The recorded answer of :meth:`leader`, when it still holds, else
        None (claunch-9hb8z.1). It holds when:

        * the roster print it was found under is unchanged
          (:meth:`roster_print`) -- no leader added, removed, re-roled or
          re-created in the meshes that answer reads;
        * the leader is a ``leader``-role member of the mesh it was found in
          (one of ``names`` for the first pass, ``found_in`` for the wide
          one) and, for the first pass, passes :meth:`first_pass_refusal`
          for *this* worker -- the record is shared by every worker of the
          same mesh set;
        * :meth:`merger` still names the recorded holder: a live session of
          this daemon holding the role, whose run there is running or
          waiting, declares a landing queue, and sits in ``repo``.
        """
        if not rec:
            return None
        lead = str(rec.get("leader") or "")
        found_in = str(rec.get("found_in") or "")
        held = rec.get("holder") or {}
        if not lead or lead == scope or lead in tried:
            return None
        roster = self.roster_print(names, wide=bool(found_in))
        if not roster or rec.get("roster") != roster:
            return None
        if found_in:
            if found_in in names:
                return None
            mesh = self.mesh.get(found_in)
            if not any(m.session == lead and LEADER in m.roles
                       and self.mesh.is_local_member(mesh, m)
                       for m in mesh.members.values()):
                return None
        else:
            seen = None
            for mname in names:
                mesh = self.mesh.get(mname)
                for _, m in sorted(mesh.members.items()):
                    if m.session == lead and LEADER in m.roles:
                        seen = (mesh, m)
                        break
                if seen is not None:
                    break
            if seen is None or self.first_pass_refusal(scope, chain, tried, lead, *seen):
                return None
        holder, why = self.merger(lead, repo, scope, [],
                                  role_in=found_in or None)
        if holder is None or (holder.cwd, holder.run) != (held.get("cwd"), held.get("run")):
            return None
        return lead, holder, "", found_in

    def first_activated(self, leads: Sequence[str]) -> str:
        """The leader among ``leads`` that was activated first.

        The order is the session's ``created_at``: the moment it was first
        made, kept across restores and respawns. Ties, and sessions with no
        stamp (which sort last), are broken by name. The order is stable. A
        run's start time would not be: it changes every round, so the same
        two leaders would trade requests from one round to the next.
        """
        def key(name: str) -> Tuple[int, str, str]:
            stamp = str(getattr(self._session(name), "created_at", "") or "")
            return (0 if stamp else 1, stamp, name)

        return min(leads, key=key)

    def wide(self, scope: str, own: Sequence[str], repo: Optional[str],
             tried: set, blind: Optional[List[str]] = None,
             deferred: Optional[List[str]] = None,
             ) -> Tuple[List[Tuple[str, Holder, str]], List[str]]:
        """([(leader, holder, mesh)], [why]) for the second pass.

        Every ``leader`` in a mesh this daemon holds that the worker is not a
        member of (``own``), when it is local, is a session of this daemon,
        and drives a landing queue in ``repo``. The relational rule of the
        first pass does not apply, for the reason :meth:`leader` gives.

        ``deferred`` is passed through to :meth:`merger`, so a wide candidate
        whose queue has not stood up is reported as a window rather than a
        plain refusal -- the same distinction the first pass makes.

        A daemon or test whose mesh object cannot enumerate its meshes (no
        ``list``) has no roster beyond the worker's own, so this pass finds
        nothing -- never an error, as everywhere else here.
        """
        lister = getattr(self.mesh, "list", None)
        if lister is None:
            return [], []
        try:
            all_meshes = lister()
        except Exception as exc:  # noqa: BLE001 - an unreadable registry
            if blind is not None:
                blind.append(f"this daemon's meshes could not be listed ({exc})")
            return [], [f"other meshes could not be listed ({exc})"]
        seen: Dict[str, Tuple[str, Holder, str]] = {}
        refused: List[str] = []
        for mesh in sorted(all_meshes, key=lambda m: getattr(m, "name", "")):
            mname = str(getattr(mesh, "name", "") or "")
            if mname in own:
                continue
            try:
                members = sorted(mesh.members.items())
            except Exception:
                if blind is not None:
                    blind.append(f"mesh {mname!r} could not be read for its leaders")
                continue
            for _, m in members:
                lead = m.session
                if LEADER not in m.roles or lead == scope or lead in seen:
                    continue
                if lead in tried:
                    # Same session the first pass already asked and refused.
                    continue
                if not self.mesh.is_local_member(mesh, m):
                    refused.append(f"leader {lead!r} in mesh {mname!r} is on another machine")
                    continue
                if self._session(lead) is None:
                    refused.append(
                        f"leader {lead!r} in mesh {mname!r} is not a session of this daemon")
                    continue
                holder, why = self.merger(lead, repo, scope, blind, role_in=mname,
                                          deferred=deferred)
                if holder is None:
                    refused.append(f"leader {lead!r} in mesh {mname!r} {why}")
                    continue
                seen[lead] = (lead, holder, mname)
        return [seen[k] for k in sorted(seen)], refused


def quiet_join(parts: Sequence[str]) -> str:
    """``"; "``-joined, empty parts dropped -- the two passes each build a
    fragment and either may be empty."""
    return "; ".join(p for p in parts if p)
