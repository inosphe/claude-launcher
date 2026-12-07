"""Onboarding: everything a new session needs before its first turn.

A session is rarely wanted on its own. It is wanted *in* a mesh, driving a
particular run, with an opening instruction — and until all three have landed
it is a terminal nobody is listening to, or an agent that does not know why it
exists. The agent-facing spawn endpoint has composed those steps into one call
from the beginning; this module is that composition lifted out so the human
paths (``POST /api/sessions``, ``claunch new-session``, the web form) do the
same thing, in the same order, with the same failure reporting.

Two ideas hold it together.

**Preflight before create.** Everything that can be checked without a session
is checked first: does the mesh exist, is the handle free, is the workflow
declared in this directory. That has to happen up front anyway — the system
prompt is fixed when the PTY starts, so anything going into it must be known
before the session is built — and it turns "the session came up, then the join
failed" into a 400 with nothing created.

**One opening block, not three.** The mesh briefing, the workflow assignment
and the opening task used to be three independently idle-gated pastes racing
each other into the same terminal; the race was real enough to need a settle
constant tuned against the paste-Enter delay. Composed here, they are one
message: ordered, atomic, and impossible to interleave.

**Arranged before the session runs.** :func:`arrange` does every leg — the
join, the run — while the session is registered but not yet started, and
returns the composed block. That is what lets the block be handed to ``claude``
as its positional prompt: a message on the command line is read before the
process reads a key, so it cannot be lost in the ten-odd seconds a TUI spends
between going quiet and being able to accept a submit (the failure
:meth:`Session._await_readable` describes and only partly mitigates).
Harnesses that take no such argument are typed into instead.

**A child is never alone.** A spawn that named no mesh used to produce exactly
that: a worker with no way to report back and a parent with no way to ask.
Saying nothing now means *the parent's mesh* (:func:`inherit_mesh`), and a
parent that is in none gets one opened for the pair — so "these two can talk"
is a property of being parent and child, not of having remembered a flag. The
child is then told whose it is, on both channels, because a session that does
not know who is waiting on it reports to nobody.

The same reading applies to its run (:func:`inherit_workflow`): saying nothing
means *the workflow the parent's own run pairs children with*
(``default_child_cflow``), so a leader flow and its worker flow are declared
as a pair once instead of retyped at every spawn — and a parent whose
workflow pairs with nothing gives its child nothing, rather than whatever its
role happened to volunteer.

The split between the two channels follows what is *true for how long*:

* **System prompt** (:attr:`SessionDef.identity`, claude harness only) takes
  the unchanging half — the handle this session answers to, the run it drives.
  It survives compaction and is re-injected on every restore.
* **The opening block** takes everything derived: who is reachable right now,
  which step the run is on. The member graph is rewired mid-session by
  ``connect``/``disconnect``, so freezing a roster into a system prompt would
  have the agent addressing peers it cannot reach.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from ..cflow import engine as cflow_engine
from ..cflow import state as cflow_state
from ..cflow.model import WorkflowError
from . import cflow2_web
from . import harness as harness_mod, mcp_ready, mesh_roles, spawn_events
from .harness import CLAUDE_HARNESS
from . import mesh as mesh_mod
from .mesh import LEADER_IMPLIES, LEADER_ROLE, MeshError
from . import session_opening
from .session import delivery_wake, opening_delivery, release_opening

log = logging.getLogger(__name__)

#: The ``relation`` start input of a v2 worker whose landing request goes to
#: the mesh leader (``leader:landing``) rather than its parent.
INDEPENDENT = "independent"
#: The other one: the request goes to the nearest ancestor that merges, and
#: is demoted to the mesh leader when no ancestor can (claunch-0ka8c).
STACKED = "stacked"

#: Decline the inherited team mesh while keeping the parent channel.
#: Omission means inherit, so opting out requires an explicit token.
NO_MESH = "-"

#: The same spelling, for the run: a child deliberately given none where its
#: parent's workflow would have paired it with one. Omission means *inherit*
#: here too, so refusing needs a word of its own.
NO_WORKFLOW = "-"

#: The role a child joins under when the spawn had to open a mesh for its
#: parent (:func:`_open_mesh_for`). A mesh opened on the spot has no team for
#: the child to be placed in, and the role the caller asked for describes a
#: place in a team that does not exist yet — the packaged vocabulary's
#: ``free-role`` is the one that means "nobody gave you a place here; do the
#: job you were given" (``mesh_roles.DEFAULT_YAML`` spells it as ``default``).
FREE_ROLE = "free-role"


class OnboardError(Exception):
    """A request that cannot be honoured, found before anything was created.

    Mapped to 400. Distinct from the per-leg failures reported in
    :func:`run`'s result: those happened to a session that exists.
    ``errors`` (when set) maps a v2 start input to why it was refused.
    """

    def __init__(self, message: str = "", errors: Optional[Dict[str, str]] = None) -> None:
        super().__init__(message)
        self.errors = dict(errors or {})


def error_body(exc: OnboardError) -> dict:
    """The 400 body for ``exc``: the message, plus per-field ``errors`` for
    the start form when the v2 inputs were refused."""
    out: dict = {"error": str(exc)}
    if getattr(exc, "errors", None):
        out["errors"] = dict(exc.errors)
    return out


def _subroles(raw) -> Tuple[str, ...]:
    """A request's ``subroles``: a list of names, or one comma-separated
    string. Lower-cased here so the early checks below and the join agree."""
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        return ()
    out = []
    for name in raw:
        name = str(name or "").strip().lower()
        if name and name not in out:
            out.append(name)
    return tuple(out)


@dataclass(frozen=True)
class Plan:
    """A validated onboarding request, ready to be applied to a new session."""

    mesh: str = ""
    handle: str = ""
    role: str = ""
    #: Further roles the member answers for besides ``role`` — see
    #: ``Member.subroles``. Resolved by the join like the primary is.
    subroles: Tuple[str, ...] = ()
    connect: Tuple[str, ...] = ()
    workflow: str = ""
    context: str = ""
    task: str = ""
    #: The session that asked for this one, by name — "" for a session a human
    #: created. Carried on the plan rather than passed alongside it because
    #: every leg wants it: the join keeps the child connected to it, the
    #: opening block names it, and the system prompt says who is waiting.
    parent: str = ""
    #: How the parent answers in :attr:`mesh` — usually its session name, but
    #: it may have joined under another handle, and a child told the wrong one
    #: addresses a member that is not there.
    parent_handle: str = ""
    #: The system-prompt block, or "" when there is nothing certain to say
    #: (no mesh and no workflow, a harness with no prompt to append to, or a
    #: remote join whose handle is not settled until the grant arrives).
    identity: str = ""
    #: Which runtime ``workflow`` belongs to: 1 (``cflow``) or 2 (``cflow2``,
    #: docs/cflow-v2.md), settled in preflight by :func:`cflow2_web.choose`.
    workflow_version: int = 1
    #: A v2 run's params (``workflow_params`` in the request), checked against
    #: the chart's declarations in preflight.
    workflow_params: Optional[dict] = None
    #: A v2 run's start inputs (``cflow_inputs``), normalised against the
    #: chart's ``inputs`` schema in preflight; ``None`` when it declares none.
    cflow_inputs: Optional[dict] = None
    #: The new session's profile: a v2 run resolves its capabilities from it.
    profile: str = ""
    #: Further meshes the session joins beside :attr:`mesh` (the request's
    #: ``meshes``), in the order given. A session may hold several memberships
    #: (``MeshManager.meshes_for_session`` already answers with a list, and the
    #: rail shows the extra ones as badges), but until this field the only way
    #: to get a second one was to join it after the session was up — which a
    #: spawn cannot do for a child whose whole reason for existing is to work
    #: in two teams at once.
    #:
    #: These are **additive**: each one is joined under the same handle and
    #: role as :attr:`mesh` (the spawn policy has one answer for who the child
    #: is), and a failure to join one is a warning on the create report, never
    #: a refusal of the session. The main mesh keeps its own rule — a failure
    #: there is still a refused create, because a session that cannot speak to
    #: the team it was made for has nothing to fall back on.
    extra_meshes: Tuple[str, ...] = ()

    @property
    def task_text(self) -> str:
        """The task as a reader will see it: stripped, or "" when the field
        carries only whitespace.

        A box holding spaces is not an instruction. ``SessionDef.from_dict``
        already answers that way (``task.strip() or None``), and this method
        is the same answer for the two legs here — :attr:`wanted` and
        :func:`arrange`. Without it the plan reports the task as queued while
        the definition and the opening record both hold nothing
        (claunch-1g84z.1).
        """
        return self.task.strip()

    @property
    def wanted(self) -> bool:
        return bool(self.mesh or self.workflow or self.task_text or self.parent)

    @property
    def independent(self) -> bool:
        """A v2 run whose start input ``relation`` is ``independent``: its
        landing goes to the mesh leader's queue, not its parent's."""
        return self.relation == INDEPENDENT

    @property
    def relation(self) -> str:
        """The v2 run's landing ``relation`` (``stacked`` or ``independent``),
        or empty when the child starts no v2 run that files a landing request.
        The inputs are normalised against the chart before the plan is built,
        so a worker spawned without naming one carries its default here."""
        if self.workflow_version != 2:
            return ""
        relation = str((self.cflow_inputs or {}).get("relation") or "")
        return relation if relation in (STACKED, INDEPENDENT) else ""


async def inherit_mesh(
    body: dict, *, parent: str, mesh_mgr, project: str = "", child: str = ""
) -> None:
    """Settle which mesh a child joins when its parent named none.

    Rewrites ``body['mesh']`` in place, so everything downstream — preflight,
    the join, the briefing — sees an ordinary request that happens to name a
    mesh. Run before :func:`preflight`, which is where a mesh stops being
    negotiable: the identity block is built there and the system prompt is
    fixed the moment the harness starts.

    Silence means **the parent's mesh**. A spawn is one session asking for
    another, and the pair is the point; a child that could not be spoken to
    was the common outcome of forgetting one field, and it failed silently —
    the session came up, did its work, and had nowhere to put it.

    * **One mesh** — the answer, and the case nearly every fleet is in.
    * **Several** — the parent's **main mesh**: the one it joined first
      (``joined_at``, then the name, so the answer does not depend on a
      tie). A session collects a second mesh the moment it opens one for its
      own children (a reviewer's mesh of its own), so "several" is the normal
      state of a session that has spawned before, not a mistake in the
      request. Refusing here made every spawn from such a session fail, and
      the cflow2 delegation above it fall back to a sub-agent; the first mesh
      is the team the session was created into, and it is recorded, so it is
      a fact to read rather than a guess to make. A session that means its
      *other* mesh names it on the request.
    * **None, but an ancestor is in a team** — the child joins the nearest
      such ancestor's main mesh in the role it asked for, and a fallback
      event says so (:func:`_ancestor_team_mesh`, claunch-3e47v). A
      quick-fork copy of a leader is in no mesh itself; its children belong
      with the leader's team.
    * **None** — one is opened for the pair and the parent joined into it
      (:func:`_open_mesh_for`). A parent nobody put in a mesh is not a parent
      that wants an unreachable child; it is one that never needed a mesh
      until now. The mesh is named after the parent, so its whole subtree
      lands in the same one: the next spawn finds it in exactly one mesh and
      takes this branch no further. The child joins it as
      :data:`FREE_ROLE`: there is no team here to hold a place in, and the
      role the caller asked for would claim one. This is a fallback — the
      fleet is being reshaped by a spawn — so it is also the one branch here
      that tells the user: one warning event on the parent and a warn notice
      over its terminal, naming the mesh that was opened and the child that
      landed in it (claunch-is4o4). ``child`` is that child's name, when the
      caller already has it.

    :data:`NO_MESH` opts out of a team mesh. The parent channel is still set
    up by :func:`arrange`.

    ``child`` is the new session's name, when the caller already knows it —
    it is the one this decision is about, and a caller that reports the
    fallback above needs to name it.
    """
    named = str(body.get("mesh") or "").strip()
    if named == NO_MESH:
        body.pop("mesh", None)
        return
    if named:
        return
    mine = [m for m in mesh_mgr.meshes_for_session(parent)
            if not m.get("parent_channel")]
    if not mine:
        found = _ancestor_team_mesh(parent, mesh_mgr)
        if found:
            # The parent is not in a team, but a session above it is (a
            # quick-fork copy of a leader, say): the child joins that team
            # in the role it asked for, so it reaches the leader. The
            # parent stays connected through the parent channel.
            ancestor, mesh = found
            body["mesh"] = mesh
            spawn_events.report(
                parent, kind="fallback",
                reason=(f"부모 {parent}가 어떤 팀 메시에도 속해 있지 않아 가장 가까운 조상 "
                        f"{ancestor}의 메시 {mesh}에 자식 {child or '(이름 미정)'}이 "
                        f"{body.get('role') or '요청한 역할'}로 합류한다"),
                site="onboard.inherit_mesh", mesh=mesh, parent=parent,
                ancestor=ancestor, **({"child": child} if child else {}),
            )
            return
        body["mesh"] = await _open_mesh_for(parent, mesh_mgr, project=project, child=child)
        body["role"] = FREE_ROLE
        return
    body["mesh"] = min(mine, key=_main_mesh_key)["mesh"]


def _ancestor_team_mesh(parent: str, mesh_mgr) -> Optional[Tuple[str, str]]:
    """The nearest ancestor of ``parent`` that is in a team mesh, as
    ``(ancestor, mesh)``; ``None`` when none is.

    Walks ``sdef.parent`` upward (``quick_fork_of`` when a session has no
    parent), stopping at a name that no longer resolves and at a cycle.
    ``mesh`` is the ancestor's main mesh (:func:`_main_mesh_key`); the
    parent-child channels (``parent_channel``) are not teams.
    """
    manager = getattr(mesh_mgr, "manager", None)
    if manager is None:
        return None
    seen = {parent}
    current = parent
    while True:
        try:
            sdef = manager.get(current).sdef
        except Exception:  # a name that no longer resolves ends the walk
            return None
        nxt = (getattr(sdef, "parent", None) or getattr(sdef, "quick_fork_of", None) or "")
        if not nxt or nxt in seen:
            return None
        seen.add(nxt)
        current = nxt
        teams = [m for m in mesh_mgr.meshes_for_session(current)
                 if not m.get("parent_channel")]
        if teams:
            return current, min(teams, key=_main_mesh_key)["mesh"]


def _main_mesh_key(entry: dict):
    """Sort key for "the mesh this session works in".

    Its first join, then its name. ``joined_at`` is written once, at the
    member's creation, and a session cannot join the same mesh twice
    (``MeshManager._join_local`` refuses both a taken handle and a second
    join of one session) — so the value is stable for as long as the
    membership is, and moves only if the session leaves and comes back.
    Seconds resolution means two joins can tie; the name then decides, so
    the answer never depends on the order a list happened to arrive in.

    The instants are compared as instants: a stamp written with another
    offset would sort wrongly as a string. A stamp that cannot be read is
    placed last rather than allowed to win.
    """
    stamp = str(entry.get("joined_at") or "")
    try:
        instant = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        instant = float("inf")
    return (instant, str(entry.get("mesh") or ""))


def inherit_workflow(body: dict, *, parent: str, parent_cwd: str, cwd: str) -> None:
    """Settle which run a child drives when its parent named none.

    Rewrites ``body['workflow']`` in place, the way :func:`inherit_mesh`
    rewrites the mesh, so preflight sees an ordinary request that happens to
    name a workflow. Run before it, for the same reason: the run goes into the
    system prompt, which is fixed the moment the harness starts.

    Silence means **the pair the parent's own run declares**
    (``default_child_cflow``). A leader flow and a worker flow are two halves
    of one procedure, and until now nothing said so: the child's *role* picked
    its run, so a session driving some unrelated workflow still handed its
    children the worker flow because their role was worker. Reading it off the
    parent's run instead makes the pairing a fact of the procedure being run —
    and makes "this workflow pairs with nothing" a legible answer, delivered
    as a child with no run rather than as a wrong one.

    Nothing is inherited when the parent has no live run, when its workflow
    declares no pair, or when the paired workflow is not declared where the
    child will stand — the last one logged, never raised. Inheritance is
    implicit, and an implicit default must not turn a spawn that would have
    worked (a child sent to a workspace where that workflow is not declared)
    into a refusal; the child simply starts runless, which is what it got
    before this existed.

    :data:`NO_WORKFLOW` declines the pair for one child.
    """
    named = str(body.get("workflow") or "").strip()
    if named == NO_WORKFLOW:
        body.pop("workflow", None)
        return
    if named:
        return
    paired, version = _paired(parent=parent, parent_cwd=parent_cwd, cwd=cwd)
    if paired:
        body["workflow"] = paired
        if version == 2:
            body["workflow_version"] = 2


def paired_child_workflow(*, parent: str, parent_cwd: str, cwd: str) -> str:
    """The run ``parent`` pairs a child standing in ``cwd`` with, "" for none.

    Split out of :func:`inherit_workflow` so the pickers can *show* what the
    spawn would do: the wizard's Workflow row and the dashboard's spawn modal
    preselect this, and a person who then leaves the row alone gets exactly
    what the answer here says. One reading, two surfaces -- a picker that
    computed the pair itself would be a second one, free to drift.

    A parent driving a cflow v2 run pairs through its chart's
    ``meta.default_child_cflow`` (``.cflow2/runs/<parent>/chart.json``).
    """
    return _paired(parent=parent, parent_cwd=parent_cwd, cwd=cwd)[0]


def _paired(*, parent: str, parent_cwd: str, cwd: str) -> Tuple[str, int]:
    """``(name, version)`` of the pair: the v1 run's when the parent drives
    one, else its v2 run's. The version is 2 when the paired name is a v2
    workflow the v1 layers do not also declare, or when only a v2 parent
    named it and the v2 layers declare it."""
    paired = _paired_v1(parent=parent, parent_cwd=parent_cwd, cwd=cwd)
    from_v2 = False
    if paired is None:
        paired = cflow2_web.paired_child(parent_cwd, parent)
        from_v2 = True
    if not paired:
        return "", 1
    v1 = cflow2_web.v1_names(cwd or None)
    try:
        v2 = cflow2_web.v2_names(cwd or "")
    except Exception as exc:  # noqa: BLE001 - a broken v2 layer must not break the spawn
        log.debug("could not list v2 workflows in %s: %s", cwd, exc)
        v2 = []
    if from_v2 and paired in v2:
        return paired, 2
    if paired in v1:
        return paired, 1
    if paired in v2:
        return paired, 2
    try:
        broken = cflow2_web.v2_error(paired, cwd or "")
    except Exception:  # noqa: BLE001 - the log line is all this feeds
        broken = None
    if broken:
        log.warning(
            "%r's run pairs children with %r, which does not compile in %s (%s) "
            "— child of %r starts with no run",
            parent, paired, cwd or "the daemon cwd", broken, parent,
        )
        return "", 1
    log.info(
        "%r's run pairs children with %r, which is not declared in %s "
        "— child of %r starts with no run",
        parent, paired, cwd or "the daemon cwd", parent,
    )
    return "", 1


def _paired_v1(*, parent: str, parent_cwd: str, cwd: str) -> Optional[str]:
    """The v1 run's pair: ``None`` when the parent drives no v1 run (so a v2
    run is consulted), "" when its v1 run pairs with nothing."""
    # Scoped to the parent's session name, never falling back to the
    # directory's default-scope run: that run belongs to whoever started it,
    # and pairing off a run the parent does not drive would hand the child a
    # stranger's procedure.
    try:
        status = cflow_engine.status(parent_cwd, scope=parent)
    except Exception as exc:  # a broken run must not break the spawn
        log.debug("no run to pair a child against for %r: %s", parent, exc)
        return None
    if not status or status.get("status") == "idle":
        return None
    try:
        return cflow_state.load_snapshot(parent_cwd, parent).default_child_cflow or ""
    except Exception as exc:
        log.debug("could not read %r's workflow snapshot: %s", parent, exc)
        return ""


async def _open_mesh_for(parent: str, mesh_mgr, *, project: str = "",
                         child: str = "") -> str:
    """Create a mesh for a parent that is in none, and put the parent in it.

    Named after the parent because the name has to mean something to a human
    reading ``claunch mesh ls`` later, and "the mesh s7 works in" is the only
    thing true about it at this point. A collision takes a suffix rather than
    joining whatever already holds that name — a mesh the parent is not in is
    somebody else's room.

    Deliberately *not* undone by :func:`unwind` when the spawn that triggered
    it goes on to fail. The child's leg is undone because its name returns to
    circulation and would be inherited; this one leaves a mesh holding the
    parent alone, which is not a leak but the state the next spawn wants —
    it finds the parent in exactly one mesh and joins it, instead of opening
    a second.
    """
    taken = {m.name for m in mesh_mgr.list()}
    candidates = (parent, *(f"{parent}-{i}" for i in range(2, 100)))
    name = next((c for c in candidates if c not in taken), "")
    if not name:
        raise OnboardError(
            f"could not open a mesh for {parent!r}: every name from {parent!r} "
            f"to {parent}-99 is taken — name a mesh for this child explicitly"
        )
    # Filed where the parent is: the mesh exists for the parent's subtree,
    # and a project's session list that could not reach its own meshes
    # would be the tier failing at the first spawn.
    mesh_mgr.create(name, project=project)
    # The parent is briefed as usual: it is being put in a mesh it did not ask
    # for, and a session that discovers its own membership from a child's
    # first message has been told by the wrong party.
    await mesh_mgr.join(name, parent, handle=parent)
    log.info("opened mesh %r for %r and its children", name, parent)
    # The fallback is announced (claunch-is4o4): the parent's topology just
    # changed because of a spawn, and the child it asked for joins a mesh
    # that did not exist a moment ago. The parent is the session a person is
    # looking at (the child has no viewer yet -- it is not launched), so the
    # event is filed there and the notice goes there.
    spawn_events.report(
        parent, kind="fallback",
        reason=(f"부모 {parent}가 어떤 메시에도 속해 있지 않아 {name} 메시를 새로 열었고, "
                f"자식 {child or '(이름 미정)'}이 그 메시로 들어간다"),
        site="onboard.inherit_mesh", mesh=name, parent=parent,
        **({"child": child} if child else {}),
    )
    return name


def _extra_meshes(body: dict, main: str, mesh_mgr, *,
                  main_undecided: bool = False) -> Tuple[str, ...]:
    """The request's ``meshes``: further meshes to join beside ``main``.

    Each name is read against this daemon's roster the way the main one is, so
    a typo is refused here rather than surfacing as a member that never
    arrived. Three things are dropped rather than refused, because none of them
    makes the session invalid and all of them are things a form can produce
    without meaning anything:

    * the main mesh itself (it is joined already — a session joins a mesh once,
      and ``_join_local`` refuses the second);
    * ``NO_MESH``, which in this list reads as "and no other team mesh", i.e.
      exactly the same as sending nothing;
    * duplicates, keeping the first.

    The order given is kept: the report lists the joins in the order they were
    asked for, and the main mesh keeps its own meaning as *the* mesh
    (``meshes_for_session`` orders by ``joined_at``, so the main one is also
    the first one a session collects).

    ``main_undecided`` is for the check route (claunch-lrdva), which reads a
    request before the create has settled the main mesh (a child body naming
    none inherits one). There the names are still read against the roster —
    the typo is the thing worth catching — but the "no main mesh" refusal is
    skipped, because it is the create's answer to give and a check that gave
    it early would refuse a create that succeeds.
    """
    raw = body.get("meshes")
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list = []
    for item in raw:
        name = str(item or "").strip()
        if not name or name == NO_MESH or name == main:
            continue
        if name in out:
            continue
        if "@" not in name:
            try:
                mesh_mgr.get(name)
            except MeshError:
                known = ", ".join(m.name for m in mesh_mgr.list()) or "(none)"
                raise OnboardError(
                    f"no mesh named {name!r} on this daemon — known: {known}"
                ) from None
        out.append(name)
    if out and not main and not main_undecided:
        # `meshes` beside no `mesh` would mean "join these teams but not the
        # one you are for", which is a state a session can be in but not one a
        # create form means to ask for: the main mesh decides the handle, the
        # role and the identity block, and there would be none to build them
        # from.
        raise OnboardError(
            "'meshes' adds teams beside 'mesh'; name the main mesh too, or "
            "leave 'meshes' out and join the others after the session starts"
        )
    return tuple(out)


def inherited_mesh_name(parent: str, mesh_mgr) -> str:
    """The team mesh :func:`inherit_mesh` would settle on for ``parent``'s
    child, read WITHOUT doing any of it — or "" when it would have to open one.

    For a caller that must answer where a child would land before creating
    anything (the check route, claunch-lrdva). It covers exactly the branches
    of :func:`inherit_mesh` that decide rather than act: the parent's own main
    team mesh, and the nearest ancestor's when the parent is in none. The
    branch that opens a mesh for the pair is a write (and reports a fallback
    event on the parent), so it is deliberately not reproduced — "" tells the
    caller "this one the create decides", which is the honest answer and not a
    refusal.
    """
    mine = [m for m in mesh_mgr.meshes_for_session(parent)
            if not m.get("parent_channel")]
    if mine:
        return min(mine, key=_main_mesh_key)["mesh"]
    found = _ancestor_team_mesh(parent, mesh_mgr)
    return found[1] if found else ""


#: The engine line of the opening's "run assigned at creation" blocks
#: (claunch-9hq34). A session's MCP server carries both engines' tools, and
#: each engine's status used to read only its own runs: an agent that asked
#: the other engine's status was told to start a run, and started a second.
_ENGINE_LINE_V1 = (
    "engine: cflow v1. The flow_* tools are cflow v2 and do not reach this "
    "run; do not call flow_start -- this session already holds its run.\n"
)
_ENGINE_LINE_V2 = (
    "engine: cflow v2. The cflow v1 tools (status, start, report, next, "
    "select) do not reach this run; do not call 'start' -- this session "
    "already holds its run.\n"
)


def preflight(
    body: dict,
    *,
    mesh_mgr,
    session_name: str,
    cwd: str,
    harness: str,
    parent: str = "",
    parent_cwd: str = "",
    profile: str = "",
) -> Plan:
    """Check what can be checked without a session, and build its identity.

    Raises :class:`OnboardError` rather than creating anything, so a mistyped
    mesh or workflow costs nothing. ``session_name`` may be "" when the daemon
    will generate one — the handle then defaults at join time and the identity
    block simply omits it.

    ``parent`` names the session that asked for this one. Run
    :func:`inherit_mesh` first when there is one: by the time the identity is
    built the mesh has to be settled, because that is what decides whether the
    child can be told how to answer its parent at all. ``parent_cwd`` is that
    session's directory — the second place a *generated* workflow file may
    come from (see below).

    ``workflow`` is normally a declared name. It may instead be a ``.yaml``
    path into a generated directory (:func:`cflow_state.generated_workflow`):
    that is how a planning session hands a child a procedure it wrote for
    that one child. The file is composed here, before any session exists, so
    an overlay that does not load is a 400 and not a terminal stuck at start;
    the plan then carries the resolved absolute path, which is what the run
    records as its source.
    """
    mesh = str(body.get("mesh") or "").strip()
    # DEPRECATED body "handle" (claunch-exo1o): a session's mesh handle is its
    # session name, always. A handle the request still carries (old agent
    # guidance, an old client) only hints the role when none is named --
    # mesh.legacy_handle_role -- and is then dropped, never refused.
    role = mesh_mod.legacy_handle_role(
        body.get("handle"), session_name, body.get("role"))
    handle = ""
    if (mesh and not role and not handle and parent
            and not str(body.get("name") or "").strip()
            and session_name.startswith(parent + "-")):
        # A child's auto name is the parent's plus a suffix (claunch-yz8ns), so
        # its leading word is the PARENT's: `lead-b` reads as "a lead" to the
        # handle inference and would be refused as a second exclusive leader of
        # the parent's own mesh. That shape now means "named after the parent",
        # not "the parent's role", so it claims no role — a child named none is
        # the free role, exactly as an unnameable handle is. A role the request
        # DOES name (or a handle that says one) is honoured just below.
        role = FREE_ROLE
    subroles = _subroles(body.get("subroles"))
    workflow = str(body.get("workflow") or "").strip()
    connect = tuple(
        str(h).strip() for h in (body.get("connect") or []) if str(h).strip()
    )
    local_mesh = None
    if mesh:
        # An address (mesh@machine) is a join that may pend on another
        # operator, so nothing about it is certain here — it is left to the
        # join call, and contributes no identity.
        if "@" not in mesh:
            try:
                local_mesh = mesh_mgr.get(mesh)
            except MeshError:
                known = ", ".join(m.name for m in mesh_mgr.list()) or "(none)"
                raise OnboardError(
                    f"no mesh named {mesh!r} on this daemon — known: {known}"
                ) from None
            wanted_handle = handle or session_name
            if wanted_handle and wanted_handle in local_mesh.members:
                raise OnboardError(
                    f"handle {wanted_handle!r} is already taken in mesh "
                    f"{mesh!r} — pick another session name (the handle is the "
                    f"session name)"
                )
            if wanted_handle and role:
                try:
                    # Resolve now, before a session record or mesh membership
                    # exists. The join repeats the authority-owned check, but
                    # an explicit stale/custom role can already be refused
                    # without leaving a half-onboarded terminal behind.
                    local_mesh.roleset.resolve(wanted_handle, role)
                except mesh_roles.RoleError as exc:
                    raise OnboardError(str(exc)) from None
            for sub in subroles:
                # Same early refusal for a subrole the vocabulary lacks.
                if local_mesh.roleset.canonical(sub) is None:
                    known = ", ".join(sorted(local_mesh.roleset.roles))
                    raise OnboardError(
                        f"unknown subrole {sub!r} (known: {known})"
                    )
            # An exclusive role already held live fails the CREATE, not just
            # the join: a session built anyway would come up outside its mesh,
            # and a half-arrived member is worse than a refused request. The
            # join re-checks (it is the authority), so a race between here and
            # there still cannot seat two — this is the early, legible no.
            if wanted_handle:
                holder = mesh_mgr.exclusive_holder(
                    local_mesh, wanted_handle, role, subroles
                )
                if holder is not None:
                    raise OnboardError(
                        f"mesh {mesh!r} already has a live "
                        f"{holder.role!r} ({holder.handle!r}), and that role "
                        f"is exclusive — this session was not created. Join "
                        f"under another role (a crew of your own makes you a "
                        f"worker that integrates upward), or retire "
                        f"{holder.handle!r} first"
                    )
            # A leader always holds merger (claunch-lhgfx). Added to the plan
            # here, not only at the join, so the opening's role packs and
            # what the request reports back already carry it.
            try:
                primary = local_mesh.roleset.resolve(wanted_handle, role) if wanted_handle else ""
            except mesh_roles.RoleError:
                primary = ""
            if (primary == LEADER_ROLE and LEADER_IMPLIES not in subroles
                    and local_mesh.roleset.get(LEADER_IMPLIES) is not None):
                subroles = (*subroles, LEADER_IMPLIES)
    elif role or handle or connect or subroles:
        raise OnboardError(
            "'role', 'subroles', 'handle' and 'connect' only mean something "
            "with a 'mesh' to join"
        )

    # The meshes joined *beside* the main one (the request's ``meshes``).
    # Checked here for the same reason the main mesh is: a name that does not
    # exist is a typo in the form, and the session should not be built to find
    # that out. That makes a bad NAME an error, while a join that fails for a
    # reason only the join can decide (a taken handle, a mirror that cannot be
    # reached) stays a warning — the session is still valid without the second
    # membership, and refusing the whole create over it would cost the operator
    # the work of re-typing a form whose main answer was fine.
    extra_meshes = _extra_meshes(body, mesh, mesh_mgr)

    # cflow v2 first (docs/cflow-v2.md): a name only the v2 layers declare,
    # a file in a .cflow2/generated directory (or a v1 generated file whose
    # text says `cflow: 2`), or any name when the request says
    # workflow_version 2. Everything else falls through to v1 untouched --
    # including a name both formats declare, which v1 keeps while they run
    # side by side.
    workflow_version = 1
    workflow_params = None
    cflow_inputs = None
    passive = False
    if workflow:
        try:
            chosen = cflow2_web.choose(
                workflow, body.get("workflow_version"), cwd=cwd, roots=(parent_cwd,)
            )
            if chosen is not None:
                workflow, chart = chosen
                if chart.kind != "workflow":
                    raise cflow2_web.ChoiceError(
                        f"{chart.name} is a {chart.kind}; only a workflow can be started"
                    )
                workflow_params = cflow2_web.params_for(
                    chart, body.get("workflow_params"), str(body.get("context") or "")
                )
                cflow2_web.check_params(chart, workflow_params)
                cflow_inputs = cflow2_web.check_inputs(chart, body.get("cflow_inputs"),
                                                       profile or None, harness=harness)
                workflow_version = 2
                passive = chart_is_passive(chart)
        except cflow2_web.InputsInvalid as exc:
            raise OnboardError(str(exc), exc.errors) from None
        except cflow2_web.ChoiceError as exc:
            raise OnboardError(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - compile errors of every kind
            raise OnboardError(f"v2 workflow {workflow!r}: {exc}") from None
    if workflow_version != 2 and body.get("cflow_inputs"):
        raise OnboardError(
            "'cflow_inputs' are the start inputs of a cflow v2 workflow; "
            f"{workflow or 'no workflow'!r} is not one"
        )
    if workflow_version == 2:
        pass  # resolved, compiled and its params checked above
    elif workflow and workflow.endswith((".yaml", ".yml")):
        try:
            path = cflow_state.generated_workflow(
                workflow, cwd=cwd or None, roots=(parent_cwd,)
            )
            cflow_state.load_workflow(str(path), cwd or None)
        except WorkflowError as exc:
            raise OnboardError(f"generated workflow {workflow!r}: {exc}") from None
        workflow = str(path)
    elif workflow:
        available = [name for name, _ in cflow_state.list_workflows(cwd or None)]
        if workflow not in available:
            raise OnboardError(
                f"no workflow named {workflow!r} in {cwd or 'the daemon cwd'} — "
                f"available: {', '.join(available) or '(none)'}"
            )
    elif body.get("context"):
        raise OnboardError("'context' describes a 'workflow' run — name one")

    # Resolved here, once, from the roster: the parent may have joined under a
    # handle that is not its session name, and every channel that tells the
    # child how to answer has to name the same one.
    parent_handle = ""
    if parent and local_mesh is not None:
        member = mesh_mgr.member_for_session(local_mesh, parent)
        if member is not None:
            parent_handle = member.handle

    return Plan(
        mesh=mesh,
        handle=handle,
        role=role,
        subroles=subroles,
        connect=connect,
        workflow=workflow,
        context=str(body.get("context") or ""),
        task=str(body.get("task") or ""),
        parent=parent,
        parent_handle=parent_handle,
        identity=_identity_block(
            mesh=mesh if local_mesh is not None else "",
            handle=(handle or session_name) if local_mesh is not None else "",
            workflow=workflow,
            scope=session_name,
            harness=harness,
            parent=parent,
            parent_handle=parent_handle,
            workflow_version=workflow_version,
            passive=passive,
        ),
        workflow_version=workflow_version,
        workflow_params=workflow_params,
        cflow_inputs=cflow_inputs,
        profile=profile,
        extra_meshes=extra_meshes,
    )


def _identity_block(
    *,
    mesh: str,
    handle: str,
    workflow: str,
    scope: str,
    harness: str,
    parent: str = "",
    parent_handle: str = "",
    workflow_version: int = 1,
    passive: bool = False,
) -> str:
    """The unchanging half, phrased for a system prompt.

    Empty for every harness but claude: ``--append-system-prompt`` is claude's
    flag and nothing else has a hook for it, which is why the opening block —
    not this — has to be sufficient on its own.
    """
    if harness != CLAUDE_HARNESS:
        return ""
    lines = []
    if mesh and handle:
        lines.append(
            f"You are a member of the claunch mesh {mesh!r}, with the handle "
            f"{handle!r}. That handle is yours for this whole session: it is "
            "how other members address you and how you sign what you send. "
            "Who you may reach changes as the mesh is rewired, so read the "
            "join briefing in your terminal for the current roster rather "
            "than assuming this one."
        )
    if parent:
        # Permanent because the relationship is: the graph is rewired all the
        # time, but who asked for this session never changes, and a compaction
        # that dropped it would leave an agent finishing work for nobody.
        lines.append(
            f"The claunch session {parent!r} created this one — it is your "
            "parent, and it is waiting on what you produce. Report to it: "
            "progress when the shape of the work changes, and the result when "
            "you are done. Finishing quietly is the one failure it cannot see."
            + (
                f" It answers in mesh {mesh!r} as {parent_handle!r}."
                if mesh and parent_handle
                else " The opening block names your parent channel and reply "
                "command; use rebrief to recover them when needed."
            )
        )
    if workflow and workflow_version == 2 and passive:
        # A run with no task and no agent choice (chart_is_passive): the same
        # answer as its opening block, so the two never disagree.
        lines.append(
            f"This session runs under the cflow v2 run of workflow {workflow!r}"
            + (f" (scope {scope!r})" if scope else "")
            + ". That run has no task and no choice for you: do not call "
            "flow_* tools for it. Do the opening task and end your turn; the "
            "daemon ends the run and this session when the session has been "
            "idle long enough or its deadline passes."
        )
    elif workflow and workflow_version == 2:
        lines.append(
            f"This session drives the cflow v2 run of workflow {workflow!r}"
            + (f" (scope {scope!r})" if scope else "")
            + ". It is your run, not another session's: drive it with the flow_* "
            "tools (flow_status, then flow_report / flow_select / flow_delegate) "
            "and do not start a second one in this directory."
        )
    elif workflow:
        lines.append(
            f"This session drives the cflow run of workflow {workflow!r}"
            + (f" (scope {scope!r})" if scope else "")
            + ". It is your run, not another session's: follow the /cflow "
            "protocol for it and do not start a second one in this directory."
        )
    return "\n\n".join(lines)


def role_default_workflow(
    entries: list, role: str, overrides: Optional[dict] = None
) -> Tuple[str, int]:
    """The workflow ``role`` selects on its own, as ``(value, version)`` --
    ``("", 0)`` when it selects none.

    The same answer the create form's picker and the CLI wizard pre-fill
    (:func:`wizard._workflow_default`): Settings' per-role override, else the
    highest-priority workflow declaring ``default_role: <role>`` that its own
    ``filter_roles`` admits. ``entries`` is the startable list the daemon
    serves (``/api/cflow/workflows``); ``value`` is what the picker would send
    (a bare name, or ``v2:<name>``).
    """
    from .. import wizard

    if not role:
        return "", 0
    normal = [wizard._workflow_entry(e) for e in entries or ()]
    value = wizard._workflow_default(normal, role, overrides or {})
    if not value:
        return "", 0
    if value.startswith("v2:"):
        return value, 2
    versions = {e.get("version") for e in normal if e["name"] == value}
    return value, (1 if 1 in versions or not versions else 2)


def compose_cflow_offer(*, role: str, workflow: str, version: int) -> str:
    """The opening block for a session that holds ``role``, whose role selects
    ``workflow``, and that was created without a run (claunch-val3l.1).

    Nothing is started for it: a run is begun only on its user's explicit
    yes. The block says so, says how to start it on a yes and how to record a
    no, so a mesh leader reading the roster can tell the two apart.
    """
    name = workflow[3:] if workflow.startswith("v2:") else workflow
    start = (
        f"the flow_start tool with workflow {name!r}" if version == 2
        else f"the cflow 'start' tool with workflow {name!r}"
    )
    lines = [
        "---",
        "# claunch cflow: no run -- machine-generated",
        f"role: {role} -- this role's workflow is {workflow!r}, and this "
        "session was created without a run of it.",
        "protocol: before you start the work, ask your user explicitly whether "
        f"to start {workflow!r} for this session (one question, with the two "
        "answers below). Never start it without their yes -- not on your own "
        "judgement, not because a mesh leader asks for its markers.",
        f"  yes -> start it with {start}, then follow /cflow.",
        "  no  -> record the answer: claunch cflow decline --workflow "
        f"{workflow} --reason \"<the user's answer>\". The mesh roster then "
        "shows the leader that this session runs no cflow by its user's "
        "decision, and you work the task without a run. If they change their "
        "mind later, run 'claunch cflow decline --clear' before starting it.",
        "---",
    ]
    return "\n".join(lines)


def compose_cflow_declined_note(*, workflow: str = "") -> str:
    """The opening line for a session whose operator declined a run at
    creation: recorded already, nothing to ask (claunch-val3l.1)."""
    what = f" ({workflow!r})" if workflow else ""
    return (
        f"cflow: the operator declined a workflow run{what} for this session "
        "when creating it, and that refusal is recorded on the session (the "
        "mesh roster shows it to the leader). Do not start a run; if a mesh "
        "leader asks for a run's markers, point it at the roster. If your user "
        "later asks for the run, withdraw the refusal first (claunch cflow "
        "decline --clear), then start it."
    )


def _landing_target_router(manager, mesh_mgr, slots=None):
    """The Router a spawn reads its child's receiver with: the push's own
    holders closure over every session's directory.

    ``slots`` is the wider read the precheck adds (:func:`landing_precheck`):
    the push has no later to wait for, so it needs only live runs, while a
    check made before a create must tell "no queue" from "not up yet"
    (claunch-prcea). A caller that omits it gets the push's reading.
    """
    from . import cflow2_triggers as v2
    from .landing_route import Router

    return Router(manager, mesh_mgr, v2.landing_holders(manager, v2.session_cwds(manager)),
                  slots=slots)


def _landing_target(manager, mesh_mgr, cwd: str, name: str, parent: str,
                    relation: str = INDEPENDENT, mesh: str = ""):
    """(receiver session, why) for a child's landing request, read with the
    same :class:`.landing_route.Router` call the push makes for ``relation``:
    the leader for an independent child; for a stacked one the nearest
    ancestor that merges, else the leader it is demoted to (claunch-4ec0k).
    Blocking (git reads); call it in a thread.

    ``mesh`` is the mesh the child will join, once the create has settled it
    (``Plan.mesh``, after :func:`inherit_mesh`). The child is not on the
    roster at this point, so without it the walk reads an empty membership
    and cannot find the leader the join is about to put it beside -- the same
    blindness :func:`landing_precheck` fixes from the create body
    (claunch-prcea). ``"-"`` says the child joins no team mesh.
    """
    from ..cflow import landing as cflow_landing

    if cflow_landing.common_dir(cwd) is None:
        # The route would then take a queue in any repository; wiring a
        # leader of another one is what this edge must never do.
        return None, f"no git readable in {cwd}, so its repository's leader cannot be told"
    router = _landing_target_router(manager, mesh_mgr)
    stated = str(mesh or "").strip()
    if stated == NO_MESH:
        router.worker_meshes[name] = ""
    elif stated:
        router.worker_meshes[name] = stated
    if relation == STACKED:
        # The child's record may not carry its parent yet at the join; the
        # stated one is what the ancestor walk starts from.
        if parent is not None:
            router.parents[name] = parent
        found = router.stacked(cwd, name)
    else:
        found = router.independent(cwd, name, parent=parent)
    if not found.owner:
        return None, found.why
    notes = [found.demoted] if found.demoted else []
    if found.found_in:
        notes.append(f"found in mesh {found.found_in!r}, not the child's own")
    return found.owner, "; ".join(notes)


#: The grades :func:`landing_precheck` answers with.
PRECHECK_NONE = "none"        # a receiver is known: nothing to say
PRECHECK_WARNING = "warning"  # nobody to take the request: say so, go on
PRECHECK_ERROR = "error"      # it could not be decided: do not go on


def landing_precheck(manager, mesh_mgr, *, cwd: str, name: str, parent: str = "",
                     relation: str = "", body: Optional[dict] = None) -> dict:
    """Read where this session's landing request would go, *before* it exists.

    The same :class:`.landing_route.Router` call the push makes
    (:func:`_landing_target`), read for a caller that is about to create the
    session rather than one that already has it. ``name`` is the name the
    session will take (and, for a v2 worker, the run's scope).

    Three grades, and the difference between them is what a caller may do:

    * :data:`PRECHECK_NONE` — a receiver was resolved. Nothing to say.
    * :data:`PRECHECK_WARNING` — the walk found **nobody** to take the request
      (no ancestor that merges, no mesh leader that drives a landing queue).
      The session is still worth creating: the operator may be wiring the
      team around it, or about to hand it an independent branch. What the
      warning buys is the one thing that was missing before — the failure used
      to be silent until the run's landing request vanished
      (claunch-od1mx, claunch-yz8ns).
    * :data:`PRECHECK_ERROR` — the walk stopped on something it **could not
      read** (``Target.undecidable``: a mesh membership, a run slot). That is
      not "no receiver"; it is "nobody checked", and acting on it either way
      is a guess. So this one is not dismissible, unlike the warning.

    ``relation`` empty means the session files no landing request at all (it
    starts no v2 run, or its run declares no ``relation``) — there is nothing
    to check and the answer is ``applicable: False``. Checking a session that
    will never land would produce a warning about a queue it was never going
    to use, which reads to an operator as a defect in the create.

    ``body`` is the create request, so a session created *with* start inputs
    already says which relation it will run under (:attr:`Plan.relation`);
    a caller that has not built a plan yet passes the ``relation`` directly.

    Blocking (git reads through the Router); the route calls it in a thread.
    Never raises: a precheck that throws would turn a check into a refusal.
    """
    sent = str(relation or "").strip()
    if sent not in (STACKED, INDEPENDENT):
        sent = str(((body or {}).get("cflow_inputs") or {}).get("relation") or "").strip()
    out: dict = {
        "applicable": sent in (STACKED, INDEPENDENT),
        "level": PRECHECK_NONE,
        "relation": sent,
        "owner": None,
        "why": "",
        "undecidable": False,
        "passed": [],
        "demoted": "",
        "found_in": "",
        "deferred": "",
    }
    if not out["applicable"]:
        out["why"] = ("this session starts no run that files a landing request, "
                      "so there is no receiver to check")
        return out
    from ..cflow import landing as cflow_landing

    if cflow_landing.common_dir(cwd) is None:
        # The route would take a queue in any repository, and naming one is a
        # guess about a repository this session is not in.
        out["level"] = PRECHECK_ERROR
        out["undecidable"] = True
        out["why"] = f"no git repository is readable in {cwd}"
        return out
    try:
        from . import cflow2_triggers as v2

        router = _landing_target_router(
            manager, mesh_mgr,
            slots=v2.landing_slots(manager, v2.session_cwds(manager)))
        if parent:
            router.parents[name] = parent
        # The create body's own answer for the session's mesh. A child is not
        # on the roster until the create joins it, and a create that names
        # `mesh` has already said where it will be -- reading the empty
        # membership instead made a spawn's own mesh read as "no mesh"
        # (claunch-prcea). `NO_MESH` is recorded as an empty string, which is
        # the other definite answer: this session joins no team mesh, so a
        # landing request of its own has nobody to take it. Absent, the
        # roster answers as before.
        stated = str((body or {}).get("mesh") or "").strip()
        if stated == NO_MESH:
            router.worker_meshes[name] = ""
        elif stated:
            router.worker_meshes[name] = stated
        if sent == STACKED:
            found = router.stacked(cwd, name)
        else:
            found = router.independent(cwd, name, parent=parent or None)
    except Exception as exc:  # noqa: BLE001 - a check must not become a refusal
        out["level"] = PRECHECK_ERROR
        out["undecidable"] = True
        out["why"] = f"the landing receiver could not be read ({exc})"
        return out
    out.update({
        "owner": found.owner or None,
        "why": found.why or "",
        "undecidable": bool(found.undecidable),
        "passed": list(found.passed or ()),
        "demoted": found.demoted or "",
        "found_in": found.found_in or "",
        "deferred": found.deferred or "",
    })
    if found.undecidable:
        out["level"] = PRECHECK_ERROR
    elif not found.owner and not found.deferred:
        out["level"] = PRECHECK_WARNING
    # A walk whose only reason for having no owner is a queue that has not
    # stood up yet grades NOTHING (claunch-prcea). The receiver exists; the
    # window is about when the walk ran. Grading it a warning would tell an
    # operator to expect a lost request; grading it an error would make the
    # create form refuse to create anything for as long as a leader sat
    # between rounds (`sessionPrecheck` blocks on errors).
    return out


def precheck_message(result: dict, name: str = "") -> str:
    """One sentence for a precheck result, said the same way wherever it
    travels (the create response's ``warnings``/``errors``, the form's notice,
    the agent's tool result).

    Written once so that a fact phrased three ways does not read as three
    different conditions.
    """
    level = result.get("level")
    who = f"session {name!r}" if name else "this session"
    if level == PRECHECK_ERROR:
        return (
            f"landing receiver could not be checked for {who}: "
            f"{result.get('why') or 'the walk hit a fact it could not read'}. "
            "This is not a session with no receiver — it is one whose routing nobody could establish, "
            "so it cannot be dismissed. Fix what could not be read (the worker's mesh membership, "
            "a run slot) and check again."
        )
    if level == PRECHECK_WARNING:
        return (
            f"no session would take a landing request from {who}: "
            f"{result.get('why') or 'no ancestor that merges and no mesh leader with a landing queue'}. "
            "The session can still be created, and its run's landing request will go nowhere until a "
            "merger or leader is reachable from its mesh (the silent failure in claunch-od1mx)."
        )
    return ""


def extra_mesh_warnings(extra: List[dict], name: str = "") -> List[str]:
    """One sentence per ``extra_meshes`` entry that did not join.

    Same rule as :func:`precheck_message`: the create response, the form and
    the agent's tool result all carry this text, so it is written once. The
    ``pending`` case is its own sentence — a remote join waiting on another
    daemon's operator is not a failure, and phrasing it as one would send the
    caller looking for a bug in a working mesh.
    """
    out: List[str] = []
    for row in extra or ():
        if row.get("ok"):
            continue
        mesh = row.get("mesh") or "?"
        who = f"session {name!r} " if name else ""
        if row.get("pending"):
            out.append(
                f"{who}did not join mesh {mesh!r}: the join is PENDING that "
                "mesh's owner's approval (a remote join never queues itself). "
                "It lands when the grant arrives; until then the session is "
                "in its main mesh only."
            )
            continue
        out.append(
            f"{who}did not join mesh {mesh!r}: {row.get('error') or 'the join failed'}. "
            "The session was created with its main mesh; join the others when "
            "the cause is fixed ('claunch mesh join' / the dashboard's mesh enrol form)."
        )
    return out


async def _landing_leader(plan: Plan, name: str, handle: str, *, cwd: str,
                          mesh_mgr, manager) -> dict:
    """Connect a v2 worker child to the session its landing request will go
    to, when that is not its parent (whom the join already wires). Never
    raises: the report says who was connected, or why nobody was.

    For an independent child that is the leader (claunch-u7nu3). For a
    stacked one it is the nearest ancestor that merges -- usually the parent,
    and then nothing new is opened -- or, when no ancestor can (a parent
    driving improv-coordinator-v2, a worker with no stack, no parent at
    all), the leader the request is demoted to (claunch-4ec0k). Without the
    edge, the run's landing-channel check found no channel and stopped at a
    person's gate before every landing."""
    relation = plan.relation or INDEPENDENT
    try:
        owner, why = await asyncio.to_thread(
            _landing_target, manager, mesh_mgr, cwd, name, plan.parent, relation,
            mesh=plan.mesh)
    except Exception as exc:  # noqa: BLE001 - the spawn goes on without it
        return {"connected": False, "why": f"the landing receiver could not be read ({exc})"}
    if not owner:
        return {"connected": False, "why": why}
    mesh = mesh_mgr.get(plan.mesh)
    lead = mesh_mgr.member_for_session(mesh, owner)
    if lead is None:
        missing = f"{owner!r} has no member in mesh {plan.mesh!r}"
        return {"connected": False, "session": owner,
                "why": f"{missing}; {why}" if why else missing}
    out = {"connected": True, "session": owner, "handle": lead.handle}
    if why:
        out["why"] = why
    if lead.handle == handle or mesh.connected(handle, lead.handle):
        return out
    try:
        await mesh_mgr.set_member_link(plan.mesh, handle, lead.handle, enabled=True)
    except MeshError as exc:
        return {**out, "connected": False, "why": str(exc)}
    return out


def _sleeping_parent(manager, parent: str) -> bool:
    """Whether ``parent`` is a held or paused record rather than a running
    session.

    A quick-fork may be copied from one -- the transcript is on disk, and
    the fork only reads it (s7466) -- but joining that parent into the
    private parent/child channel would wake it. A hold is the operator's
    memory decision and a pause is their stop, so the route is not made
    here: the copy keeps its ``parent`` pointer, and a merge types into the
    origin without this route. Any other exited parent is left to the join,
    whose own refusal is the accurate one.
    """
    if manager is None or not parent:
        return False
    try:
        rec = manager.get(parent)
    except Exception:  # noqa: BLE001 - no record answers the same as awake
        return False
    return bool(getattr(rec, "exited", False)) and bool(
        getattr(rec, "held_at", None) or getattr(rec, "paused_at", None))


async def arrange(plan: Plan, *, name: str, cwd: str, mesh_mgr,
                  manager=None) -> Tuple[dict, str]:
    """Do every leg of a validated plan, for a session that does not exist yet.

    Returns ``(report, block)``: one report entry per leg attempted, so a
    partial success stays legible, and the opening message composed from
    whatever succeeded. Nothing here touches a terminal — ``name`` is a
    reserved session name, which is all a mesh join and a cflow run need — so
    the block is in hand before the harness is spawned and can be given to it
    directly.

    The caller owns the session that follows. If it fails to start, undo this
    with :func:`unwind`. ``manager`` lets the join find a v2 worker
    child's landing receiver (:func:`_landing_leader`); without one that
    edge is not made.
    """
    result: dict = {}
    sections: list = []

    if plan.mesh:
        joined = await _join(plan, name, mesh_mgr=mesh_mgr, cwd=cwd, manager=manager)
        result["mesh"] = joined
        if joined.get("briefing"):
            sections.append(joined.pop("briefing"))
        else:
            joined.pop("briefing", None)
        if plan.extra_meshes:
            result["meshes_extra"] = await _join_extra(
                plan, name, joined, mesh_mgr=mesh_mgr)

    if plan.parent and not _sleeping_parent(manager, plan.parent):
        # Establish the route before launch; its reply command leads the
        # opening even when the requested team join failed or is pending.
        # A sleeping parent is skipped: joining it would wake it (see
        # _sleeping_parent).
        try:
            channel = await mesh_mgr.ensure_parent_channel(name, plan.parent)
        except Exception:
            await unwind(result, name=name, cwd=cwd, mesh_mgr=mesh_mgr)
            raise
        result["parent_channel"] = channel
        sections.insert(0, _parent_block(plan, channel=channel))

    if plan.workflow:
        started = await _start_workflow(plan, name=name, cwd=cwd)
        result["workflow"] = started
        if started.get("ok") and plan.workflow_version == 2 and started.get("passive"):
            sections.append(
                "---\n"
                "# claunch cflow2: run assigned at creation -- machine-generated\n"
                f"workflow: {plan.workflow} (cflow v2)\n"
                f"scope: {started.get('scope')}\n"
                + (f"context: {plan.context}\n" if plan.context else "")
                + "protocol: this run has no task and no choice for you. Do "
                "not call flow_status or any flow_* tool for it. Do the "
                "opening task; when it is done, end your turn. The daemon "
                "ends the run, and this session with it, once the session "
                "has been idle long enough or its deadline passes.\n"
                "---"
            )
        elif started.get("ok") and plan.workflow_version == 2:
            sections.append(
                "---\n"
                "# claunch cflow2: run assigned at creation -- machine-generated\n"
                f"workflow: {plan.workflow} (cflow v2)\n"
                f"scope: {started.get('scope')}\n"
                + (f"context: {plan.context}\n" if plan.context else "")
                + "protocol: this run is yours to drive. Follow /cflow (its "
                "'cflow v2 runs' section) — call the flow_status tool to see "
                "the active tasks and choices, do each task, and report it "
                "with flow_report (flow_select for a choice, flow_delegate for "
                "a delegated node).\n"
                "new task: a user message that brings a new task while this "
                "run waits on something else is not work to do outside the "
                "run. Call flow_status first; then take it in through the "
                "run (an open question's new-task option, or "
                "flow_request_move to a force_target node) and stop until a "
                "person answers.\n"
                + _ENGINE_LINE_V2
                + "---"
            )
        elif started.get("ok"):
            sections.append(
                "---\n"
                "# claunch cflow: run assigned at creation -- machine-generated\n"
                f"workflow: {plan.workflow} (cflow v1)\n"
                f"scope: {started.get('scope')}\n"
                + (f"context: {plan.context}\n" if plan.context else "")
                + "protocol: this run is yours to drive. Follow /cflow — call "
                "the cflow 'status' tool (the MCP tool named 'status', not "
                "flow_status) to see where it stands, then continue from "
                "there with 'report', 'next' and 'select'.\n"
                + _ENGINE_LINE_V1
                + "---"
            )
        else:
            # Say so in the terminal too. A run that failed to start is
            # otherwise invisible to the agent, which would sit waiting for
            # work that was never filed.
            sections.append(
                f"note: the workflow {plan.workflow!r} this session was "
                f"created with did not start ({started.get('error')})."
            )

    # ``plan.task_text`` decides *whether* there is a task, and ``plan.task``
    # is what gets appended. A field of spaces is not a task, so nothing is
    # appended and nothing is reported as queued — reporting it while neither
    # the definition nor the opening record holds anything is the mismatch
    # this round fixes (claunch-1g84z.1). A real task is appended verbatim as
    # before: leading indentation in an instruction can be content (a markdown
    # block the caller wrote on purpose), and only the *judgement* about
    # emptiness moves here.
    if plan.task_text:
        sections.append(plan.task)
        result["task"] = {"ok": True, "queued": True}

    return result, "\n\n".join(sections)


def _parent_block(plan: Plan, *, channel: Optional[dict] = None) -> str:
    """Who is waiting, and the exact command that answers them.

    The system prompt carries the same fact and outlives this block, so the
    duplication is deliberate: the prompt is what survives a compaction, and
    this is what is on screen during the first turn — the turn where a child
    decides whether reporting back is part of the job.

    The reply line is a whole command rather than a description of one. An
    agent that has to assemble ``claunch mesh send`` from the briefing and the
    handle will sometimes assemble it wrong, and a misaddressed report reads
    to its parent exactly like no report at all.
    """
    mesh = channel["mesh"] if channel else plan.mesh
    parent_handle = channel["parent_handle"] if channel else plan.parent_handle
    reply = (
        f"claunch mesh send {mesh} {parent_handle} \"...\""
        if mesh and parent_handle
        else "(no shared mesh -- you have no channel back; say so in your reply)"
    )
    return (
        "---\n"
        "# claunch: the session that created you -- machine-generated\n"
        f"parent: {plan.parent}\n"
        + (f"parent_handle: {parent_handle}\n" if parent_handle else "")
        + f"reply: {reply}\n"
        "protocol: this session exists because that one asked for it. Send it "
        "progress when the shape of the work changes, and the result when you "
        "are done -- it cannot see your terminal, so silence reads as nothing "
        "happening.\n"
        "---"
    )


async def unwind(report: dict, *, name: str, cwd: str, mesh_mgr) -> None:
    """Undo an :func:`arrange` whose session then failed to start.

    Both legs leave state keyed to a session name, and that name goes back into
    circulation the moment the create fails — so a membership or a run left
    behind here does not merely leak, it is inherited by whatever session takes
    the name next. Best-effort: this runs while another error is already on its
    way to the caller, and a failure to tidy up must not replace it.
    """
    channel = report.get("parent_channel") or {}
    if channel.get("created"):
        try:
            mesh_mgr.delete(channel["mesh"])
        except Exception as exc:  # noqa: BLE001 — best effort
            log.warning("could not undo parent channel for %r: %s", name, exc)
    joined = report.get("mesh") or {}
    if joined.get("ok"):
        try:
            await mesh_mgr.leave(joined["mesh"], joined["handle"])
        except Exception as exc:  # noqa: BLE001 — best effort
            log.warning("could not undo mesh join for %r: %s", name, exc)
    # The meshes joined beside the main one (Plan.extra_meshes). Released the
    # same way and for the same reason: the name is about to be handed to
    # whoever takes it next, and a leftover membership there would arrive with
    # a handle that session never asked for.
    for extra in report.get("meshes_extra") or ():
        if not extra.get("ok"):
            continue
        try:
            await mesh_mgr.leave(extra["mesh"], extra["handle"])
        except Exception as exc:  # noqa: BLE001 — best effort
            log.warning("could not undo mesh %r join for %r: %s",
                        extra.get("mesh"), name, exc)
    started = report.get("workflow") or {}
    if started.get("ok") and started.get("version") == 2:
        try:
            from ..cflow2 import runtime as cflow2_runtime

            cflow2_runtime.abort("the session failed to start", cwd=cwd, scope=name)
        except Exception as exc:  # noqa: BLE001 — best effort
            log.warning("could not undo cflow2 run for %r: %s", name, exc)
    elif started.get("ok"):
        try:
            cflow_engine.abort(by="claunch", cwd=cwd, scope=name)
        except Exception as exc:  # noqa: BLE001 — best effort
            log.warning("could not undo cflow run for %r: %s", name, exc)


async def _join(plan: Plan, name: str, *, mesh_mgr, cwd: str = "", manager=None) -> dict:
    """Enrol the session and return the briefing text for the opening block.

    Who the new member may talk to is **the join's** decision, not this
    function's: it connects the child to its parent and to whatever the mesh's
    ``auto_link`` rules match, and everything else stays closed (see
    ``MeshManager._wire_member``). The conservative direction — a child that
    cannot yet reach a peer says so and asks, while a child wired to everyone
    by default has already broadcast to them by the time anyone notices the
    arrangement was wrong.

    What is left here is ``connect``: the extra peers the *spawner* named, one
    call at a time so each goes through the same authority check a hand edit
    does. They are opened after the join rather than passed into it because
    they are the caller's decision about this one child, not a property of the
    mesh's shape.

    A v2 worker child (:attr:`Plan.relation`) is also connected to the
    session its landing request will go to (:func:`_landing_leader`): its
    landing-nudge and settle asks message that session, and no ``auto_link``
    rule joins a child to anybody but its parent. An independent child's is
    the leader :meth:`.landing_route.Router.independent` names
    (claunch-u7nu3); a stacked child's is the ancestor
    :meth:`.landing_route.Router.stacked` names, or the leader it is demoted
    to when no ancestor merges (claunch-4ec0k). Both only name a session
    that drives a landing queue in the child's own repository, so a leader
    of another repository is never wired.
    """
    try:
        # The briefing is held back so it can go out inside the opening block
        # rather than as a paste racing it — and so it is built *after* the
        # isolation below, which decides what it is allowed to list.
        with mesh_mgr.defer_briefing(name):
            member = await mesh_mgr.join(
                plan.mesh, name, handle=plan.handle, role=plan.role,
                subroles=plan.subroles,
            )
    except MeshError as exc:
        return {"ok": False, "error": str(exc)}
    if isinstance(member, dict):  # a remote join pended for approval
        return {"ok": False, "pending": member}

    out = {
        "ok": True,
        "mesh": plan.mesh,
        "handle": member.handle,
        "role": member.role,
        "subroles": list(member.subroles),
    }
    mesh = mesh_mgr.get(plan.mesh)
    for peer in sorted(set(plan.connect)):
        if peer == member.handle or mesh.connected(member.handle, peer):
            continue
        try:
            await mesh_mgr.set_member_link(
                plan.mesh, member.handle, peer, enabled=True
            )
        except MeshError as exc:
            out.setdefault("connect_errors", {})[peer] = str(exc)
    if plan.relation and manager is not None:
        out["landing_leader"] = await _landing_leader(
            plan, name, member.handle, cwd=cwd, mesh_mgr=mesh_mgr, manager=manager)
    out["connected_to"] = mesh.neighbours(member.handle)

    try:
        out["briefing"] = mesh_mgr.briefing_block(mesh_mgr.get(plan.mesh), member)
    except MeshError:
        pass  # deleted between the join and here; the session still exists
    return out


async def _join_extra(plan: Plan, name: str, main: dict, *, mesh_mgr) -> List[dict]:
    """Join the session into :attr:`Plan.extra_meshes`, one leg at a time.

    Returns one entry per mesh named, in order, each ``{mesh, ok, ...}``: the
    handle it joined under, or ``error`` saying why it did not. A failure here
    is **never** a refusal of the session (see :attr:`Plan.extra_meshes`): the
    main mesh is what the session was made for, and a second membership that
    could not be arranged is a fact its caller should hear, not a reason to
    throw away a valid create. The caller turns the failures into warnings.

    Skipped entirely when the main join did not happen: there is no handle to
    join under, and the join would refuse with a message about a member that
    does not exist rather than about the thing that actually went wrong.

    The same handle is used as the main join (``main["handle"]``) — a session
    answers to one name across its teams, which is what every other reader
    (``member_for_session``, the sender resolution, the rail) assumes. The role
    and subroles travel too: the spawn policy has one answer for who the child
    is, and inventing a second role per mesh would be an answer nobody gave.
    """
    joined = main.get("handle") or ""
    if not joined or not main.get("ok"):
        return [{"mesh": m, "ok": False,
                 "error": "the main mesh join did not happen, so there is no "
                          "handle to join under"}
                for m in plan.extra_meshes]
    out: List[dict] = []
    for mname in plan.extra_meshes:
        try:
            member = await mesh_mgr.join(
                mname, name, handle=joined, role=plan.role, subroles=plan.subroles,
            )
        except MeshError as exc:
            out.append({"mesh": mname, "ok": False, "error": str(exc)})
            continue
        if isinstance(member, dict):  # a remote join pended for approval
            out.append({"mesh": mname, "ok": False, "pending": member})
            continue
        out.append({"mesh": mname, "ok": True, "handle": member.handle,
                    "role": member.role})
    return out


async def _start_workflow(plan: Plan, *, name: str, cwd: str) -> dict:
    """Start a cflow run scoped to this session.

    Runs are keyed by ``(cwd, scope)`` and a session-scoped run uses the
    session name as its scope, so this session's agent picks it up as *its*
    run — not a sibling's, even though both sit in the same directory.

    A v2 plan (``workflow_version`` 2) starts on the cflow2 runtime instead,
    in ``<cwd>/.cflow2/runs/<name>/``, with capabilities resolved for the
    session's profile.

    Async because this runs on the daemon's event loop while a session is
    being created: the v2 start writes the run's chart snapshot on a worker
    thread rather than here (claunch-5jwx2).
    """
    if plan.workflow_version == 2:
        return await _start_v2(plan, name=name, cwd=cwd)
    try:
        payload = cflow_engine.start(
            plan.workflow, context=plan.context or None, cwd=cwd, scope=name
        )
    except Exception as exc:  # noqa: BLE001 — the engine raises several types
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "workflow": plan.workflow,
        "scope": name,
        "step": payload.get("step") or payload.get("id"),
    }


async def _start_v2(plan: Plan, *, name: str, cwd: str) -> dict:
    """The v2 half of :func:`_start_workflow`."""
    try:
        from ..cflow2 import runtime as cflow2_runtime

        chart = cflow2_web.load(plan.workflow, cwd)
        payload = await cflow2_web.start_run_async(
            chart, inputs=plan.cflow_inputs, cwd=cwd, scope=name, params=plan.workflow_params,
            caps=cflow2_runtime.resolve_caps(plan.profile or None),
            # the mesh the session was enrolled in is the one its run asks in,
            # pinned so a mesh it joins later does not make that ambiguous
            # (claunch-5itbf)
            mesh=plan.mesh or None,
            # kept on the run so flow_status shows it too (claunch-s9f1t);
            # the opening block below carries the same text
            context=plan.context or None,
        )
    except Exception as exc:  # noqa: BLE001 — compile, params, a live run...
        return {"ok": False, "error": str(exc), "version": 2}
    return {
        "ok": True,
        "workflow": plan.workflow,
        "scope": name,
        "version": 2,
        "run": payload.get("run"),
        "active": payload.get("active") or [],
        "passive": chart_is_passive(chart),
    }


def chart_is_passive(chart) -> bool:
    """Whether a v2 definition has nothing for its driver to do
    (:func:`claude_launcher.cflow2.ir.chart_is_passive`).

    Such a run (gds-job-v2: one wait inside a deadline, claunch-fvbz0; its
    budget gate is the user's, claunch-l0pak) moves and ends on the engine's
    own clock. Its opening must not send the agent to flow_status: the run
    has nothing for it to move (its only agent choice is the quiet give-up
    door, claunch-cb3kh, which the tool guidance names), and an agent told
    to drive such a run spends turns on it instead of the opening task.
    """
    from ..cflow2 import ir as cflow2_ir

    return cflow2_ir.chart_is_passive(chart)


def _typed_in(session, block, before) -> bool:
    """Whether :func:`open_with` types ``block`` in (the command line did not
    carry it, or a pre-paste step goes with it)."""
    return before is not None or bool(block) and not harness_mod.carries_opening(
        session.argv, block)


async def open_with_async(session, block: str, *, before=None) -> None:
    """:func:`open_with` for a coroutine: the owed mark is written on a worker
    and is on disk before this returns, as the sync mark was before.

    The mark is a file write (scratch + fsynced replace); on the loop it was
    in the samples of the loop stalls of 5 s or more (claunch-lrt95.6).
    """
    if _typed_in(session, block, before):
        await asyncio.to_thread(session_opening.mark_owed, session.sdef.name)
        open_with(session, block, before=before, owed_marked=True)
    else:
        open_with(session, block, before=before)


def open_with(session, block: str, *, before=None, owed_marked: bool = False) -> None:
    """Get ``block`` in front of the agent, whichever way this harness allows.

    A no-op when the harness already took the block on its command line — the
    good case, and the one :func:`arrange` exists to make possible. Otherwise
    it is typed in, in the background: the harness takes seconds to come up and
    a create call that waited for it would tie its caller to another program's
    startup time. Waiting for the terminal to be able to receive it is
    :meth:`Session.deliver`'s job, not this one's.

    Read off the argv the session actually started with, not off the harness's
    declared transport: a block too long for the command line is left off it
    (:func:`harness.carries_opening`), and a declaration alone would drop it.

    ``before`` is the pre-paste step :meth:`Session.deliver` runs once the
    terminal is ready. An opening with images passes one that puts the images
    in the composer (claunch-jmrmc); such an opening is always typed in -- the
    caller kept it off the command line -- and goes out even with no text.
    """
    if not _typed_in(session, block, before):
        # Nothing to type: whatever a background create held back for the
        # opening (session.hold_for_opening) may go now.
        release_opening(session)
        return
    # The delivery loop always runs a pre-paste step of its own (it notes
    # the attempt, _noting_attempt); ``before`` is chained after it.
    kw = {"before": before} if before is not None else {}
    plan = (
        mcp_ready.plan_for(session.sdef)
        if session.sdef.harness == harness_mod.CLAUDE_HARNESS
        else mcp_ready.Plan()
    )
    if plan.waits:
        delivery = _deliver_after_mcp(session, block, plan, **kw)
    else:
        delivery = _deliver_until_it_lands(session, block, **kw)
    if owed_marked:
        asyncio.ensure_future(delivery)
    else:
        asyncio.ensure_future(_owed_then(session.sdef.name, delivery))


async def _owed_then(name: str, delivery) -> None:
    """Mark ``name``'s opening owed, then run ``delivery``.

    Typed in, so it can be missed: the record says so until a delivery is
    confirmed, and a resume of a session it never reached hands it over then
    (deliver_owed_opening, claunch-5e0uv). The mark is a file write (scratch
    + replace), so it runs on a worker -- on the loop it was in the samples
    of the loop stalls of 5 s or more (claunch-lrt95.6) -- and is awaited
    before the delivery starts, so the landed mark can never come first. A
    coroutine caller uses :func:`open_with_async`, which has the mark on disk
    before it returns.
    """
    await asyncio.to_thread(session_opening.mark_owed, name)
    await delivery


async def _deliver_after_mcp(session, block, plan, **kw) -> None:
    """Hold a claude opening back until the session's MCP servers are up.

    The first turn of a claude session that goes out before they connect has
    no tools (claunch-xixag); see :mod:`mcp_ready`.
    """
    try:
        await mcp_ready.wait(session, plan)
    except Exception:
        log.exception("waiting for MCP before the opening of %r failed",
                      session.sdef.name)
    await _deliver_until_it_lands(session, block, **kw)


#: How long :func:`open_with` keeps trying to hand over the opening block.
#: Generous, and paid at most once per session: the block is the only thing
#: telling the agent what it exists for, so a few minutes of retrying costs
#: nothing next to a session that starts with nothing to do.
OPENING_RETRY_WINDOW = 300.0


#: Sessions whose opening :func:`_deliver_until_it_lands` is typing in right
#: now, by name, with how many such loops run. A resume while one runs is
#: left to it (a held session's loop wakes the session to deliver), so
#: :func:`deliver_owed_opening` does not type a second copy.
_typing_openings: dict = {}


def deliver_owed_opening(session) -> None:
    """Hand over the opening of a session that came back up before it had one.

    Registered as a manager respawn hook (claunch-5e0uv). A background create
    types its opening in once the program is up (claunch-6qhv4); a session
    paused before that delivery landed used to come back on resume with no
    task at all, since the loop that types it stops at the ending and a
    resume launches with ``--resume``, never the opening. The record
    (:mod:`session_opening`) says whether the opening is still owed; this
    types the recorded text in once more and the mark clears when it lands.

    Nothing happens for a session whose opening landed, one whose record
    predates the mark, or one that took its opening on the command line
    (never marked). While a loop is still typing the opening in, this waits
    for that loop to end and then reads the mark again.

    A paste that began and was then cut off (claunch-5e0uv.1) may have been
    submitted: the Enter is its own write and can go in before the program
    goes down. Such an opening is looked for in the session's conversation
    first; found as a user message, it is marked landed and not typed again.
    Not found, or a conversation this cannot read, and it is typed in once.

    The images the opening carried go in with it again while their files
    are still in the session's folder (opening_images.claimed); any that are
    gone are named in the text, as a failed paste is."""
    name = session.sdef.name
    if session.exited:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _typing_openings.get(name):
        asyncio.ensure_future(_after_the_running_loop(session))
        return
    found = session_opening.owed(name)
    if found is None:
        return
    if found.get("attempted"):
        asyncio.ensure_future(_deliver_unless_seen(session, found))
    else:
        _hand_over_owed(session, found)


async def _after_the_running_loop(session) -> None:
    """Look again once the loop typing this opening has ended.

    The loop may still be counted when the session comes back: a resume
    inside its one-second wait between attempts finds it there. A loop that
    follows a hold types into the woken session itself and clears the mark;
    one whose session was paused returns at its next check without typing.
    Either way the mark then says whether the opening is still owed."""
    name = session.sdef.name
    deadline = time.monotonic() + OPENING_RETRY_WINDOW
    while _typing_openings.get(name) and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
    if _typing_openings.get(name):
        return
    deliver_owed_opening(session)


async def _deliver_unless_seen(session, found: dict) -> None:
    """Type an owed opening whose paste began, unless the conversation
    shows it arrived."""
    name = session.sdef.name
    try:
        seen = await asyncio.to_thread(opening_in_conversation, session.sdef,
                                       found["text"])
    except Exception:
        log.exception("looking for the opening of %r in its conversation failed",
                      name)
        seen = None
    if seen:
        log.info("the opening of %r is in its conversation; not typed again",
                 name)
        await asyncio.to_thread(session_opening.mark_landed, name)
        return
    if session.exited or _typing_openings.get(name):
        return
    _hand_over_owed(session, found)


#: How much of the second probe line is looked for in the conversation.
OPENING_PROBE_CHARS = 200

#: The shortest single line taken as a probe on its own. Shorter lines
#: (``ok``, a list marker, a date) recur in unrelated messages.
OPENING_PROBE_MIN_CHARS = 20


def _is_content(line: str) -> bool:
    """A line of words: no rule, heading or block tag."""
    ln = line.strip()
    return (bool(ln) and any(ch.isalnum() for ch in ln)
            and not ln.startswith(("#", "[claunch")))


def _segments(lines) -> list:
    """``lines`` split at the daemon's blocks (``---`` / ``# claunch ...`` /
    ``---``) quoted in them, the blocks left out. A markdown rule before a
    heading of the task's own stays: only the daemon's headings start
    ``# claunch``."""
    out, part, i = [], [], 0
    while i < len(lines):
        if lines[i].strip() == "---":
            nxt = next((j for j in range(i + 1, len(lines)) if lines[j].strip()),
                       None)
            if nxt is not None and lines[nxt].lstrip().startswith("# claunch"):
                end = next((j for j in range(nxt + 1, len(lines))
                            if lines[j].strip() == "---"), len(lines) - 1)
                out.append(part)
                part, i = [], end + 1
                continue
        part.append(lines[i])
        i += 1
    out.append(part)
    return out


def _probe(text: str, task: str = "") -> str:
    """A regular expression that finds this opening and not another message.

    Every block the daemon types shares its framing: ``---`` rules around a
    ``# claunch ...`` heading and header lines, and the prompt packs an
    opening starts with are the same text in every session of a workspace.
    A probe on that framing finds any of those messages (claunch-5e0uv.1
    review). The opening's own words are its task, the last part the
    daemon composes (:func:`arrange`): when ``task`` stands in ``text`` as
    written, the probe is taken from it, past any daemon block it quotes
    (claunch-5e0uv.1.1 -- a task that ends with such a block left nothing
    after the opening's last rule). When it does not, or gives no probe (a
    short one-line task), the opening's own words are taken to follow its
    last ``---`` rule. '' when nothing tells it apart."""
    task = (task or "").strip()
    if task and task in text:
        for part in _segments(task.splitlines()):
            probe = _probe_of(part)
            if probe:
                return probe
    lines = text.splitlines()
    rules = [i for i, ln in enumerate(lines) if ln.strip() == "---"]
    return _probe_of(lines[rules[-1] + 1:] if rules else lines)


def _probe_of(lines) -> str:
    """From the first content line of ``lines`` to the second, as written
    (a heading or rule between them included, or the probe would not match
    the text it came from); the first alone only when it is long enough to
    stand for the opening. '' when there is none."""
    idx = [k for k, ln in enumerate(lines) if _is_content(ln)]
    if not idx:
        return ""
    first = lines[idx[0]].strip()
    if len(idx) == 1 or len(first) >= OPENING_PROBE_CHARS:
        first = first[:OPENING_PROBE_CHARS]
        return re.escape(first) if len(first) >= OPENING_PROBE_MIN_CHARS else ""
    span = [ln.strip() for ln in lines[idx[0]:idx[1]] if ln.strip()]
    span.append(lines[idx[1]].strip()[:OPENING_PROBE_CHARS])
    return r"\s+".join(re.escape(ln) for ln in span)


def opening_in_conversation(sdef, text: str) -> Optional[bool]:
    """Whether ``text`` was said to the agent in ``sdef``'s conversation.

    True when a user message holds its probe (:func:`_probe`, from
    ``sdef.task`` when the opening carries it), False when
    the conversation is readable and none does, None when there is nothing
    to tell by: no conversation to read (the harness keeps none, or it is
    not found), or nothing in the opening that tells it apart.
    """
    from . import transcript_view

    probe = _probe(text, str(getattr(sdef, "task", "") or ""))
    if not probe:
        return None
    hits = transcript_view.search(
        sdef.name, sdef, query=probe, regex=True, ignore_case=False, limit=1,
        roles=("user",), prose_only=True,
    )
    if hits.get("source") is None:
        return None
    return bool(hits.get("matches"))


def _hand_over_owed(session, found: dict) -> None:
    """Type an owed opening in, with the images it carried."""
    from . import opening_images

    name = session.sdef.name
    names = found.get("image_names")
    if names is None:
        names = opening_images.claimed(name) if found.get("images") else []
    images, gone = [], []
    for image in names:
        path = opening_images.claimed_path(name, image)
        if path is None:
            gone.append(image)
        else:
            images.append(opening_images.Image(path,
                                               opening_images.media_type(image)))
    text = found["text"]
    if gone:
        text += ("\n\nThese opening images are no longer on this machine and "
                 "were not pasted: " + ", ".join(gone))
    if not images:
        open_with(session, text)
        return
    from . import api as api_mod

    step, factory = api_mod._opening_image_step(session, images, text)
    open_with(session, factory, before=step)


def _noting_attempt(name: str, before=None):
    """The pre-paste step for an opening: it notes on the record that a
    paste began (:func:`session_opening.mark_attempted`, claunch-5e0uv.1),
    then runs ``before`` (an opening's images). :meth:`Session._deliver`
    runs it once the terminal is ready and the composer clear, right ahead
    of the paste; a delivery that never got that far leaves no note."""
    async def step() -> None:
        await asyncio.to_thread(session_opening.mark_attempted, name)
        if before is not None:
            await before()
    return step


async def _deliver_until_it_lands(session, block, *, before=None) -> None:
    """Type the opening block in, retrying while the terminal is not free.

    ``deliver`` declines rather than typing over a human composing at that
    keyboard (:meth:`Session.deliver`), and one refused attempt used to be
    the end of this one's only message. So it asks again until it lands or
    the window closes — the session is brand new, so in practice the first
    attempt is also the last.
    """
    name = session.sdef.name
    _typing_openings[name] = _typing_openings.get(name, 0) + 1
    try:
        deadline = time.monotonic() + OPENING_RETRY_WINDOW
        while time.monotonic() < deadline:
            # An ending already asked for (a pause, a kill) is not a terminal
            # to type into, even while its exit is still on its way. A hold
            # is the exception: delivering to it wakes the session
            # (session._deliver_after_hold), and that is how it gets this.
            if ((session.exited or getattr(session, "kill_requested", False))
                    and not getattr(session, "held_at", None)):
                return
            with delivery_wake("notice"), opening_delivery():
                delivered = await session.deliver(
                    block, before=_noting_attempt(name, before))
            if delivered:
                await asyncio.to_thread(session_opening.mark_landed, name)
                return
            await asyncio.sleep(1.0)
        log.warning(
            "opening block for %r never landed within %.0fs",
            name, OPENING_RETRY_WINDOW,
        )
    finally:
        left = _typing_openings.get(name, 0) - 1
        if left > 0:
            _typing_openings[name] = left
        else:
            _typing_openings.pop(name, None)
        # Landed, given up or cancelled: the deliveries a background create
        # held back for it (session.hold_for_opening) go now.
        release_opening(session)
