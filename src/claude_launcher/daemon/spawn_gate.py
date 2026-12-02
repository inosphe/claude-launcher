"""The approval gate an agent's request for a session waits behind
(claunch-iw5i8.15, widened by claunch-iw5i8.16).

Creating a session is the person's action (``claunch new-session`` is refused
inside a managed session), so an agent's ask for one goes through this gate:
the web UI shows it as a notification card with a countdown, and the person
approves, rejects, extends the deadline or takes it over by hand.

Who files one: an agent's child spawn (MCP ``spawn`` or ``claunch spawn`` from
a managed session, except a ``reviewer`` child), an agent's ask for a
top-level session (``spawn`` with ``root``), and the operator v2 agent route
(:mod:`operators_v2`), whose request must name the user message it acts on
and is a top-level ask.

Two kinds of request:

``spawn`` -- create a new session. ``scope`` says which:

* ``root`` -- a top-level session from ``spec`` (a ``POST /api/sessions``
  body); ``child_spec`` is the same session as a child of the asker (a
  ``POST /api/sessions/{asker}/children`` body), the fallback.
* ``child`` -- a child of the asker from ``spec`` (a children body).

* **Approved** -- the session is created as asked (``create``). A create
  that fails settles the request as ``failed`` with the error.
* **Manual** -- the person opens the New session form (root) or the spawn
  child form (child) seeded with ``spec`` and creates it themselves. The
  request does NOT settle: it stays pending with the clock paused
  (:data:`HOLD_MANUAL`) so closing the form, or not creating anything,
  leaves a card that still offers Approve / Reject / Manual (the same form
  again). It ends only when the form's create reports its session back
  (:meth:`link`), the person rejects it, or the asker withdraws it —
  claunch-uzo40. ``+5 min`` on a held request restarts the countdown.
  The form offers both tabs whatever the scope, so the person can make a
  child request top-level (or the reverse); the link says which it made
  (``created_as``) — claunch-oaxni.
* **Rejected** -- nothing is created.
* **Failed** -- not final (claunch-kt9tq): **Retry** creates it again the
  way the failed create aimed (top-level or under the asker), and
  **Manual** reopens it held for the form, as above. Each failure is kept
  in ``failures``. A failed resume takes Retry and Spawn instead (a Retry
  whose target is running again settles moot). **Reject** drops a failed
  request: until one of these answers it, the dashboard keeps it on the
  Waiting on you list beside its card.
* **Unanswered** -- after :data:`GATE_TIMEOUT` (plus every extension) an
  agent request requiring model permission expires without creating anything.
  Other child requests count as approved (th-d9e343), and a root request creates
  no top-level session: its ``child_spec`` is created as the asker's child
  instead (claunch-iw5i8.16).
* **Memory wait** (claunch-gdy6i) -- a create the memory guard refused
  (``memory_guard.ADMIT_PCT``) is filed here instead of failing, with
  ``memory_wait`` set. The clock never creates it while pressure holds: each
  deadline re-checks memory and extends the wait. The person's approval
  creates it anyway (the override in ``_spawn_gate_create``), and a reading
  below the limit makes it without waiting for the person
  (:meth:`SpawnGate.release_memory_waits`, called by the guard's clock).

``setup`` on a settled spawn says who set the session up: ``agent`` (nobody
answered; created from the agent's spec as it asked), ``approved`` (the
person approved the agent's spec), ``custom`` (the person made it in the
form). ``created_as`` says whether it was made ``root`` or ``child``.

``resume`` -- bring an exited session back on its own conversation.

* **Approved** -- the target is respawned (``manager.respawn_async``).
* **Spawn instead** -- the target stays exited and a ``spawn`` request is
  filed from the request's ``fallback`` spec.
* **Rejected** -- nothing is relaunched and nothing is created.
* **Unanswered** -- ``expired``: the target is not resumed, and a ``spawn``
  request is filed from ``fallback`` (which then waits behind its own
  deadline). The user's decision: a resume nobody approved does not happen.
* **Moot** -- the target is running again by some other way.

Both kinds take **Extend** (the deadline moves out by :data:`EXTENSION`, as
many times as pressed) and **Withdrawn** (only the asker).

Every settlement is typed into the asking session's terminal (``notify``)
and handed to ``on_settle`` (the operator's feed). Pending requests are kept
in ``spawn-requests.json`` so a daemon restart does not drop the question;
their timers are re-armed when the daemon's loop starts (:meth:`start`), and
a deadline that passed while the daemon was down gets :data:`BOOT_GRACE`
seconds so the person can see the card before the clock answers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from .. import atomic, projects, workspaces

log = logging.getLogger(__name__)

FILE = "spawn-requests.json"

#: How long an unanswered request waits for a person (the user's 5 minutes).
GATE_TIMEOUT = 300.0
#: How much one Extend adds to a pending request's deadline.
EXTENSION = 300.0
#: The least time a request re-armed at daemon start is given.
BOOT_GRACE = 60.0

#: Settled records kept for the asker and the notification history to read.
KEEP_SETTLED = 40
#: Pending requests one asker may hold at once.
MAX_PENDING_PER_ASKER = 10
REASON_MAX = 4000

SPAWN = "spawn"
RESUME = "resume"
KINDS = (SPAWN, RESUME)

#: Where a spawn request's session goes: top-level, or under the asker.
ROOT = "root"
CHILD = "child"
SCOPES = (ROOT, CHILD)

#: Who set a created session up (``setup`` on a settled spawn).
SETUP_AGENT = "agent"
SETUP_APPROVED = "approved"
SETUP_CUSTOM = "custom"
#: ``decided_by`` of a create the memory guard released (no person answered).
MEMORY_FREED = "memory"

PENDING = "pending"
CREATING = "creating"
RESUMING = "resuming"

#: ``hold`` on a pending spawn request: the person pressed Manual and took
#: the session over in the form. The status stays ``pending`` -- the request
#: still holds the gate and the card still answers -- but its clock is paused
#: and no timer is armed, so an abandoned form never auto-creates a session
#: behind the person's back (claunch-uzo40). :meth:`SpawnGate.link`,
#: :meth:`SpawnGate.reject` and :meth:`SpawnGate.withdraw` end it;
#: :meth:`SpawnGate.extend` clears the hold and restarts the countdown.
HOLD_MANUAL = "manual"
APPROVED = "approved"
#: Read-only now: daemons before claunch-uzo40 settled a request here when
#: the person pressed Manual, which is the bug that change fixed. A held
#: request is ``pending`` with :data:`HOLD_MANUAL`, so nothing writes this.
MANUAL = "manual"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"
FAILED = "failed"
EXPIRED = "expired"
SPAWNED = "spawned"
MOOT = "moot"

#: States in which the request still holds the gate.
OPEN = (PENDING, CREATING, RESUMING)

#: ``(spec, asker, record) -> (status, payload)``: the session-create path.
#: ``record["created_as"]`` says which: ``root`` (``spec`` is a
#: ``POST /api/sessions`` body) or ``child`` (a children body, under the
#: asker); ``record["setup"]`` says who set it up.
Create = Callable[[dict, str, dict], Awaitable[Tuple[int, dict]]]


class GateRefused(Exception):
    """The request cannot be filed or settled as asked (HTTP 400/403/409)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(when: Optional[datetime] = None) -> str:
    # Milliseconds, not whole seconds: a deadline is now + the caller's
    # timeout, and truncating both to seconds dropped up to a second of it
    # (claunch-wkju9).
    return (when or _now()).isoformat(timespec="milliseconds")


def _parse(stamp) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def clean_reason(text) -> str:
    reason = str(text or "").strip()
    if len(reason) > REASON_MAX:
        reason = reason[:REASON_MAX].rstrip() + " ...(truncated)"
    return reason


#: The seven rows a spawn card spells out (claunch-mgope, claunch-8x6v2,
#: claunch-1x549.1), in display order. ``workspace`` and ``worktree`` are two
#: rows on purpose: a workspace is a registered DIRECTORY, a worktree is a git
#: CHECKOUT of the repository inside one, and one row carrying both ("alpha
#: (new worktree)") read as if the workspace were the checkout. ``model`` sits
#: beside ``profile`` because the two are the same question asked twice --
#: whose login the child holds, and which model it runs as.
CARD_FIELDS = ("project", "profile", "model", "workspace", "worktree", "role", "workflow")

#: What an EMPTY row means, for the rows where empty is a real answer. The
#: card renders these beside the dash; a person reading "role —" cannot tell
#: "nobody chose one" from "the daemon lost it" (claunch-8fvr5). A role is
#: not "free-role when empty": it is inferred from the handle's leading word
#: and only an unnameable handle falls back (mesh_roles.RoleSet.infer). The
#: note says where it comes from rather than resolving it — the vocabulary in
#: force can be a mesh's own override, which this side cannot see, and a
#: guessed role on an approval card is worse than none.
_EMPTY_MEANS = {
    "role": "from the handle, else free-role",
    "workflow": "no run",
    "model": "the profile's own model",
}


def _dir_label(path: str) -> str:
    """A directory as the person registered it: the workspace it lives in
    (``name`` or ``name/sub``), else the path itself."""
    try:
        owner = workspaces.owning(path)
    except Exception:  # a broken config must not take the card down
        owner = None
    if owner is None:
        return path
    sub = workspaces.subpath(owner, path)
    return f"{owner.name}/{sub}" if sub else owner.name


def _arrival_cwd(spec: dict, asker: dict) -> str:
    """The directory a child would arrive in, settled the way
    ``spawn.check`` settles it: a named workspace, else a named ``cwd``, else
    the asker's own checkout.

    A project's default workspace does not enter here. ``spawn.check`` moves
    a child to it only when the request names no directory *and no worktree*
    (``spawn._MOVES_THE_CHILD``), and this row is read only for a request
    that carries one."""
    token = str(spec.get("workspace") or "").strip()
    if token:
        from .. import spawn as spawn_mod

        return spawn_mod.resolve_workspace(token)
    return str(spec.get("cwd") or "").strip() or str(asker.get("cwd") or "")


def _derived_start(spec: dict, asker: Optional[dict]) -> tuple:
    """``(branch, problem)``: the start ``spawn.make_worktree`` would derive
    for this child, or a sentence saying why the card cannot tell.

    The derivation itself is :func:`claude_launcher.spawn.stack_base`, the one
    place that rule lives, called with the daemon's own two inputs: the
    directory the child arrives in and the asker's checkout (``parent_cwd``,
    where the parent's branch is read — claunch-lf9ks.5). Calling it with the
    arrival alone would show the arrival checkout's branch as the base and
    approve a start the tree record never carries.

    A checkout that already exists, or a branch of that name, is reused: the
    start is ignored and the tree record carries no base, so the row shows
    none either (:func:`claude_launcher.spawn.cuts_new_branch`,
    claunch-lf9ks.1.1).

    An empty branch with an empty problem is "nothing to derive": the daemon
    records no ``base_branch`` either (main checkout, trunk, detached, a
    relation that is not explicitly ``stacked`` — absent, empty or
    independent, claunch-7l7z7 —, an explicit start the request already named,
    or a checkout that will be reused). A
    problem means the read failed; the card says so on the row rather than
    guess, and never fails with it (claunch-lf9ks.1)."""
    if not asker:
        return "", ""
    from .. import spawn as spawn_mod
    from .. import worktree as worktree_mod

    try:
        cwd = _arrival_cwd(spec, asker)
        wanted = str(spec.get("worktree") or "").strip()
        # A checkout or branch that already exists is reused and the start is
        # ignored, so the tree record carries no base for it -- showing one
        # here would approve a base the record will not have
        # (claunch-lf9ks.1.1). An ``auto`` name is newly generated, so the
        # derived start still applies.
        if (wanted and wanted not in (spawn_mod.AUTO_WORKTREE,
                                      worktree_mod.SPAWN_AUTO)
                and not spawn_mod.cuts_new_branch(cwd, wanted)):
            return "", ""
        return spawn_mod.stack_base(
            cwd,
            str(asker.get("name") or ""),
            spec,
            parent_cwd=str(asker.get("cwd") or ""),
        ), ""
    except Exception as exc:  # noqa: BLE001 -- the card must not fail on a broken read
        return "", f"derived start unavailable: {exc}"


def _worktree_row(spec: dict, *, top_level: bool, asked: Optional[dict],
                  asker: Optional[dict] = None) -> dict:
    """The checkout row: which git worktree the session would run in.

    The row above (``workspace``) names the DIRECTORY; this one names the
    CHECKOUT of the repository in it, and the two are separate answers.

    - a top-level body's ``worktree: ""`` present means a NEW checkout with
      the generated name (the root spec always carries the key);
    - a child body's ``worktree: auto`` means the same, because the child
      has no name to build ``<parent>-<child>-<stamp>`` from before it is
      staged (``spawn.check`` refuses ``true``/``false``/``""`` on a child
      body, claunch-ouvjx, so the card never offers them as answers);
    - any other non-empty string is that checkout — a new one of that name,
      or the existing one it names, which is the daemon's call at create time;
    - absent, or ``none``, on a child body means no checkout of its own: it
      runs in the asker's working copy.

    ``asked`` is the agent's own body when ``spec`` is the daemon's
    completion of it, so a ``new`` the daemon added reads as inherited.
    ``branch_from`` / ``rebase_onto`` ride here rather than as rows of their
    own: they only qualify this one answer.

    A child request that names neither gets the start the daemon will derive
    (``spawn.stack_base``) shown as ``from <branch>``, so the person approves
    the base the tree record will carry rather than a blank
    (claunch-lf9ks.1). ``asker`` is the asking session's definition: its
    checkout is where that branch is read, and the arrival directory is
    settled from ``spec`` the way the create path settles it."""
    raw = spec.get("worktree")
    source = spec if asked is None else asked
    word = raw.strip().lower() if isinstance(raw, str) else ""
    if top_level:
        if word:
            value = raw.strip()
        elif "worktree" in spec:
            value = "new (generated name)"
        else:
            value = ""
    elif raw is None:
        value = ""
    elif word == "auto":
        value = "new (generated name)"
    elif word == "none":
        value = ""
    elif isinstance(raw, str) and word not in ("", "true", "false"):
        value = raw.strip()
    else:
        # "", a boolean or "true"/"false": spawn.check refuses it with the
        # right spelling (claunch-ouvjx); the card says so rather than show
        # an answer the daemon will not take.
        shown = str(raw).lower() if isinstance(raw, bool) else repr(raw)
        return {"value": f"invalid: {shown} (use auto or none)",
                "inherited": False}
    if not value:
        # No checkout of its own: it runs in the asker's working copy. The
        # blank row is that answer, the way an empty role or workflow reads.
        return {"value": "", "inherited": False}
    bits = [value]
    branch_from = str(spec.get("branch_from") or "").strip()
    rebase_onto = str(spec.get("rebase_onto") or "").strip()
    if branch_from:
        bits.append(f"from {branch_from}")
    if rebase_onto:
        bits.append(f"rebased onto {rebase_onto}")
    row = {"value": " ".join(bits), "inherited": "worktree" not in source}
    if not top_level and not branch_from and not rebase_onto:
        # Nobody named a start: the daemon derives one from the asker's own
        # branch when it has one, and the row shows it. Only a child reaches
        # that path — a root create resolves its checkout without a start.
        derived, problem = _derived_start(spec, asker)
        if derived:
            row["value"] += f" from {derived}"
        elif problem:
            row["note"] = problem
    return row


def card_facts(spec: Optional[dict], asker: Optional[dict] = None, *,
               top_level: bool = False, asked: Optional[dict] = None,
               project_home: bool = True, paired_workflow: str = "") -> Dict[str, dict]:
    """What the session a request would create runs as, one row per
    :data:`CARD_FIELDS` -- ``{"value": str, "inherited": bool}``.

    ``spec`` is the request's spec; ``asker`` the asking session's
    definition (``SessionDef.to_dict()``), or ``None`` when it is gone. A
    field the spec leaves out is filled the way the spawn path fills it
    (:func:`claude_launcher.spawn.validate`): profile, model, directory and
    project from the asker, a ``:HARNESS`` profile onto the asker's profile, a
    named project with no directory to its default workspace when
    ``project_home`` (``spawn.allow_workspace``) lets it. Those rows say
    ``inherited`` so the card can tell the person which values the agent
    chose and which it merely did not touch. An empty ``value`` means there
    is none (no role, no workflow).

    ``top_level`` reads ``spec`` as a ``POST /api/sessions`` body (a root
    request, a resume's fallback), where a ``worktree`` key that is present
    but empty means a new worktree with the generated name. ``asked`` is
    what the agent itself sent when ``spec`` is the daemon's completion of
    it (a root request's ``child_spec``): a row it did not name is
    inherited even though ``spec`` spells the value out.

    ``paired_workflow`` is the run the asker's own run pairs a child with
    (:func:`claude_launcher.daemon.onboard.paired_child_workflow`): a child
    spec that names no workflow gets it at create time
    (``onboard.inherit_workflow``), so the row shows it as inherited rather
    than as none (claunch-1pfnx). ``-`` declines the pair and reads as none."""
    spec = spec or {}
    asker = asker or {}

    def row(value, inherited=False):
        return {"value": str(value or ""), "inherited": bool(inherited and value)}

    def named(*keys):
        source = spec if asked is None else asked
        return any(str(source.get(k) or "").strip() for k in keys)

    def pick(key):
        own = str(spec.get(key) or "").strip()
        return row(own, not named(key)) if own else row(str(asker.get(key) or "").strip(), True)

    facts = {"project": pick("project"), "profile": pick("profile")}
    # Which model the child runs as is a separate row from the profile: a
    # CHILD that names none inherits its asker's model (``spawn.validate``'s
    # ``child["model"] = parent.get("model")``), so "no model named" is not
    # "the profile's default" there. A top-level request is the other way
    # round: ``api._root_spec`` carries the asker's profile over and nothing
    # about its model, so an unnamed model really is the profile's own
    # (claunch-1x549.1).
    facts["model"] = row(str(spec.get("model") or "").strip()) if top_level else pick("model")
    if not facts["project"]["value"]:
        facts["project"] = row(projects.DEFAULT)
    chosen = facts["profile"]["value"]
    base = str(asker.get("profile") or "").split(":")[0]
    if chosen.startswith(":") and base:
        facts["profile"]["value"] = base + chosen
    home = (projects.default_cwd(str(spec["project"]))
            if spec.get("project") and project_home else None)
    moved = named("workspace", "cwd", "project")
    if spec.get("workspace"):
        where = row(str(spec["workspace"]), not moved)
    elif spec.get("cwd"):
        where = row(_dir_label(str(spec["cwd"])), not moved)
    elif home:
        where = row(_dir_label(home), not moved)
    else:
        where = row(_dir_label(str(asker.get("cwd") or "")) if asker.get("cwd") else "", True)
    # The workspace row says only where: the checkout is the next row's
    # question, and folding it in here read as "the workspace is the
    # worktree" (claunch-8x6v2).
    facts["workspace"] = where
    facts["worktree"] = _worktree_row(spec, top_level=top_level, asked=asked,
                                      asker=asker)
    facts["role"] = row(str(spec.get("role") or "").strip())
    flow = str(spec.get("workflow") or "").strip()
    if flow:
        facts["workflow"] = row("" if flow == "-" else flow)
    else:
        facts["workflow"] = row(paired_workflow.strip(), True)
    # An empty row is an answer, and the card has to say WHICH one: a dash
    # read as "the daemon could not fill this in" (claunch-8fvr5). These are
    # the rows where empty is a real outcome rather than a missing value.
    for key, note in _EMPTY_MEANS.items():
        if not facts[key]["value"]:
            facts[key]["note"] = note
    return facts


def _models_open() -> bool:
    """Whether an agent may name a child's model under the policy in force
    (``spawn.allow_args``). A config that cannot be read counts as shut: the
    hint below must never offer a route that ends in SpawnDenied."""
    try:
        from .. import spawn as spawn_mod
        return spawn_mod.SpawnPolicy.load().allow_args
    except Exception:  # noqa: BLE001 -- unreadable config: the shut answer
        return False


def model_retry_hint(scope: str = CHILD) -> str:
    """What an agent does about a spawn the model rule held back
    (claunch-ie4cv): the corrected request, spelled out, when the policy lets
    it name a model -- agents that were only told "needs approval" sat on
    the cancellation instead of retrying -- and the person's approval plus the
    config key when it does not (claunch-1x549.2)."""
    if not _models_open():
        return ("Ask the person to approve the original request; a retry that names "
                "a model itself needs 'spawn.allow_args: true' in "
                "~/.claude-launcher/.claunch.yaml.")
    if scope == ROOT:
        return ("Do not wait on it: a 'root' ask cannot carry a model, so ask again "
                "WITHOUT 'root' (as your child) and WITH 'model': 'large' (code changes, "
                "multi-step work), 'medium' (somewhat hard tasks) or 'small' "
                "(lookups, light chores), the other fields "
                "unchanged. That retry is the expected fix, not a duplicate, and it is "
                "created even if nobody answers.")
    return ("Do not wait on it: call spawn again with the same fields plus 'model': "
            "'large' (code changes, multi-step work), 'medium' (somewhat hard "
            "tasks) or 'small' (lookups, light "
            "chores). That retry is the expected fix, not a duplicate, and it is "
            "created even if nobody answers.")


def outcome_message(record: dict) -> str:
    """The block typed into the asking session when its request settles."""
    rid = record.get("id") or "?"
    status = record.get("status")
    by = record.get("decided_by") or "?"
    head = f"[claunch spawn-request {rid}]"
    if record.get("kind") == RESUME:
        target = record.get("target") or "?"
        follow = record.get("followup")
        if status == APPROVED:
            body = (f"approved: session {target} was resumed (by {by}). It knows "
                    "nothing of your request -- message it with the work.")
        elif status == FAILED:
            body = f"approved, but the resume of {target} failed: {record.get('error') or 'unknown error'}"
        elif status in (EXPIRED, SPAWNED):
            why = "nobody answered in time" if status == EXPIRED else f"{by} chose a new session"
            body = (f"{target} stays exited ({why}); "
                    + (f"spawn request {follow} was filed from your fallback." if follow
                       else "no fallback was given, so nothing was created."))
        elif status == REJECTED:
            body = f"rejected: {target} stays exited and nothing is created (by {by})."
        elif status == MOOT:
            body = f"closed: {record.get('note') or f'session {target} is running again'}"
        else:
            body = f"{status}: session {target}"
        return f"{head} {body}"
    created = record.get("created") or "?"
    form = "spawn child form" if record.get("scope") == CHILD else "New session form"
    if record.get("hold") == HOLD_MANUAL:
        # Still open: the person pressed Manual (claunch-uzo40). The request
        # waits with its clock paused until they create the session, reject
        # it, or the asker withdraws it.
        by = record.get("held_by") or by
        body = (f"taken over by hand ({by}): the person is creating the session in the "
                f"{form}. The request stays open -- you are told when a session is "
                "created for it, or when it is rejected or withdrawn.")
    elif status == APPROVED and record.get("setup") == SETUP_CUSTOM:
        # The form offers both tabs (claunch-oaxni), so where it was made is
        # said outright: a child request can come back top-level, and then
        # the session is not the asker's child to poll, message or kill.
        if record.get("created_as") == ROOT and record.get("scope") == CHILD:
            where = ("top-level, not as your child: it is not in your children, "
                     "so follow it as any other session")
        elif record.get("created_as") == CHILD and record.get("scope") == ROOT:
            where = "as your child, not top-level"
        elif record.get("created_as") == CHILD:
            where = "as your child"
        else:
            where = "top-level"
        body = f"the person created session {created} by hand from your request ({by}), {where}."
    elif status == APPROVED and record.get("decided_by") == MEMORY_FREED:
        where = "as your child" if record.get("created_as") == CHILD else "top-level"
        body = (f"memory pressure cleared: session {created} was created {where}, "
                "without waiting for a person. It starts on the task you gave.")
    elif status == APPROVED and record.get("setup") == SETUP_AGENT:
        if record.get("scope") == ROOT:
            body = (f"nobody answered: no top-level session was made; session {created} "
                    "was created as your child from your spec instead. It starts on the "
                    "task you gave.")
        else:
            body = (f"nobody answered: session {created} was created as your child from "
                    "your spec. It starts on the task you gave.")
    elif status == APPROVED:
        where = "as your child" if record.get("created_as") == CHILD else "top-level"
        body = (f"approved (by {by}): session {created} was created {where}. "
                "It starts on the task you gave; follow it from your poll.")
    elif status == REJECTED:
        body = f"rejected (by {by}): nothing was created. Do not ask again for the same work."
    elif status == EXPIRED and record.get("permission_reason"):
        # What this sentence may offer is what WORKS under the policy in
        # force. A model named in a retry is gated by ``spawn.allow_args``
        # (``spawn._GATED_FIELDS``), which defaults to False, so "retry with
        # small or large" sent the agent into a 403 on the default daemon
        # (claunch-1x549.2). The person's approval is the one route that is
        # always open, and the config key is named for whoever would rather
        # open the other one.
        body = (f"cancelled: {record['permission_reason']} No session was created. "
                + model_retry_hint(record.get("scope") or CHILD))
    elif status == FAILED:
        body = f"approved, but the create failed: {record.get('error') or 'unknown error'}"
    else:
        body = f"{status}"
    hook = record.get("on_created") or {}
    if hook.get("ok") is False:
        body += f" Thread guest invitation failed: {hook.get('error') or 'unknown error'}."
    return f"{head} {body}"


class SpawnGate:
    """The spawn and resume requests of one daemon, pending and settled.

    Everything runs on the daemon's event loop; the awaits (create, respawn)
    are guarded by the transient ``creating``/``resuming`` states, so a
    second press, or the timer firing during one, finds nothing pending.
    """

    def __init__(
        self,
        *,
        manager,
        path: Optional[Path] = None,
        create: Optional[Create] = None,
        notify: Optional[Callable[[str, str], bool]] = None,
        on_settle: Optional[Callable[[dict], None]] = None,
        model_permission: Optional[Callable[[str, dict], str]] = None,
        timeout: float = GATE_TIMEOUT,
    ) -> None:
        self.manager = manager
        self.path = Path(path) if path is not None else None
        self._create = create
        self._notify = notify
        self._model_permission = model_permission
        #: Called with every settled record (the operator's feed line).
        self.on_settle = on_settle
        self.timeout = timeout
        self.records: Dict[str, dict] = {}
        self._timers: Dict[str, asyncio.TimerHandle] = {}
        self._load()

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #
    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable %s; starting with no spawn requests", self.path)
            return
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            # A create or respawn the previous daemon was in the middle of
            # did not finish with it: the question goes back to the person.
            if row.get("status") in (CREATING, RESUMING):
                row["status"] = PENDING
            self.records[str(row["id"])] = row

    def _save(self) -> None:
        if self.path is None:
            return
        self._trim()
        body = json.dumps(list(self.records.values()), ensure_ascii=False, indent=1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.path) as tmp:
                tmp.write_text(body, encoding="utf-8", newline="\n")
                atomic.replace(tmp, self.path)
        except OSError:
            log.exception("could not write %s", self.path)

    def _trim(self) -> None:
        settled = [r for r in self.records.values() if r.get("status") not in OPEN]
        settled.sort(key=lambda r: r.get("decided_at") or r.get("requested_at") or "")
        for row in settled[:-KEEP_SETTLED] if len(settled) > KEEP_SETTLED else []:
            self.records.pop(row["id"], None)

    # ------------------------------------------------------------------ #
    # the clock
    # ------------------------------------------------------------------ #
    async def start(self, _app=None) -> None:
        """Arm the timers of the pending requests read from disk (aiohttp
        ``on_startup``: the loop is running from here on)."""
        floor = _now() + timedelta(seconds=BOOT_GRACE)
        changed = False
        for row in self.records.values():
            # A request the person took over by hand has no clock to arm: the
            # deadline it carries is only where it stopped (claunch-uzo40).
            if row.get("status") != PENDING or row.get("hold"):
                continue
            deadline = _parse(row.get("deadline"))
            if deadline is None or deadline < floor:
                row["deadline"] = _stamp(floor)
                changed = True
            self._arm(row)
        if changed:
            self._save()

    async def cancel(self, _app=None) -> None:
        """The daemon is going down: free the timers. The records stay on
        disk and are re-armed by the next daemon's :meth:`start`."""
        for rid in list(self._timers):
            self._clear(rid)

    def _arm(self, row: dict) -> None:
        self._clear(row["id"])
        deadline = _parse(row.get("deadline")) or _now()
        delay = max(0.0, (deadline - _now()).total_seconds())
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop yet: start() arms it
        self._timers[row["id"]] = loop.call_later(delay, self._fire, row["id"])

    def _clear(self, rid: str) -> None:
        timer = self._timers.pop(rid, None)
        if timer is not None:
            timer.cancel()

    def _fire(self, rid: str) -> None:
        self._timers.pop(rid, None)
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING or row.get("hold"):
            return
        asyncio.ensure_future(self.expire(rid))

    async def expire(self, rid: str) -> Optional[dict]:
        """Settle an unanswered request, checking model permission before creation."""
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING or row.get("hold"):
            return None
        if row.get("memory_wait"):
            # Memory decides this one, not the clock: while pressure holds
            # the wait is extended rather than answered by creating anyway.
            return await self.check_memory_wait(row, MEMORY_FREED)
        if row.get("kind") == RESUME:
            return self._resume_to_spawn(row, EXPIRED, "timeout")
        self._clear(rid)
        if row.get("check_model_permission") and self._model_permission:
            spec = row.get("child_spec") if row.get("scope") == ROOT else row.get("spec")
            row["permission_reason"] = self._model_permission(row["session"], spec or {})
        if row.get("permission_reason"):
            self._mark(row, EXPIRED, "timeout")
            return self._finish(row)
        return await self._create_from(row, "timeout", as_child=True, setup=SETUP_AGENT)

    async def check_memory_wait(self, row: dict, decided_by: str) -> Optional[dict]:
        """One look at memory for a waiting create (claunch-gdy6i): create the
        session when the guard would admit it now, otherwise keep the card up
        and extend the wait."""
        from . import memory_guard

        if row.get("status") != PENDING or row.get("hold"):
            return None
        refusal = memory_guard.admission_refusal("a new session")
        if refusal is not None:
            self._extend_wait(row, refusal)
            return dict(row)
        self._clear(row["id"])
        return await self._create_from(row, decided_by,
                                       as_child=row.get("scope") == CHILD,
                                       setup=SETUP_AGENT)

    def mark_memory_wait(self, rid: str, refusal: str) -> dict:
        """``rid`` is the create the memory guard just refused (claunch-gdy6i):
        the request it drove becomes the wait, rather than a second request
        being filed for the same spec. The person's approval still creates it
        (:func:`_spawn_gate_create`), and a low reading creates it without
        them (:meth:`release_memory_waits`)."""
        row = self.records.get(rid)
        if row is None:
            raise GateRefused(404, f"no spawn request with id {rid!r}")
        # The create had set ``creating``; the wait is pending again.
        row["status"] = PENDING
        row["memory_wait"] = True
        self._extend_wait(row, refusal)
        return dict(row)

    def _extend_wait(self, row: dict, refusal: str) -> None:
        """Still refused: the request stays pending, its deadline moves on,
        and the reading that refused it is kept on the row for the card."""
        row["extensions"] = int(row.get("extensions") or 0) + 1
        row["deadline"] = _stamp(_now() + timedelta(seconds=self.timeout))
        row["memory"] = refusal
        self._save()
        self._arm(row)

    def install(self, clock) -> None:
        """Make ``clock`` (the daemon's :class:`memory_guard.MemoryGuardClock`)
        create this gate's memory waits whenever it reads below
        ``memory_guard.ADMIT_PCT`` (claunch-gdy6i). The daemon calls this once
        at boot; :meth:`release_memory_waits` does the work."""
        clock.on_free(self.release_memory_waits)

    async def release_memory_waits(self, pct: Optional[float] = None) -> List[str]:
        """Create the requests the memory guard left waiting, now that its
        reading is low enough. The daemon's :class:`memory_guard.
        MemoryGuardClock` calls this on every tick under ``ADMIT_PCT``: the
        person who was asked is not waited for (claunch-gdy6i). Returns the
        ids of the requests that were created."""
        released: List[str] = []
        for row in list(self.records.values()):
            if row.get("status") != PENDING or not row.get("memory_wait"):
                continue
            if row.get("hold"):
                continue  # the person is in the form with it; their press decides
            done = await self.check_memory_wait(row, MEMORY_FREED)
            if done is not None and done.get("status") == APPROVED:
                released.append(str(done.get("id") or ""))
        return released

    # ------------------------------------------------------------------ #
    # the ask
    # ------------------------------------------------------------------ #
    def _check_asker(self, session: str) -> None:
        if not session:
            raise GateRefused(400, "session (the asking session) is required")
        held = sum(1 for r in self.records.values()
                   if r.get("session") == session and r.get("status") in OPEN)
        if held >= MAX_PENDING_PER_ASKER:
            raise GateRefused(
                409, f"{session} already has {held} pending spawn requests; "
                "wait for the person to answer them")

    def _record(self, kind: str, session: str, reason: str, basis: Optional[dict]) -> dict:
        now = _now()
        return {
            "id": secrets.token_hex(6),
            "kind": kind,
            "session": session,
            "reason": reason,
            "basis": dict(basis or {}),
            "requested_at": _stamp(now),
            "deadline": _stamp(now + timedelta(seconds=self.timeout)),
            "extensions": 0,
            "status": PENDING,
            "decided_by": None,
            "decided_at": None,
        }

    def submit_spawn(self, *, session: str, spec: dict, reason: str,
                     basis: Optional[dict] = None, origin: Optional[str] = None,
                     scope: str = ROOT, child_spec: Optional[dict] = None,
                     permission_reason: str = "", check_model_permission: bool = False,
                     memory_wait: bool = False) -> dict:
        """File a request to create a session from ``spec``: top-level
        (``scope`` root; ``child_spec``, default ``spec``, is what an
        unanswered request creates under the asker instead) or as the
        asker's child (``scope`` child).

        ``memory_wait`` is the memory guard's (claunch-gdy6i): the create was
        refused for memory pressure and this record is the wait. Its clock
        never creates the session while pressure holds -- it re-checks and
        extends -- and the person's approval makes it anyway
        (:func:`_spawn_gate_create` passes the override). The daemon's memory
        guard calls :meth:`release_memory_waits` when the pressure lifts."""
        session = str(session or "").strip()
        reason = clean_reason(reason)
        self._check_asker(session)
        if scope not in SCOPES:
            raise GateRefused(400, f"scope must be one of {', '.join(SCOPES)}")
        if not isinstance(spec, dict) or not spec:
            raise GateRefused(400, "spec (the session to create) is required")
        if child_spec is not None and not isinstance(child_spec, dict):
            raise GateRefused(400, "child_spec must be a session spec")
        if not reason:
            raise GateRefused(400, "reason is required: the person decides on it alone")
        record = self._record(SPAWN, session, reason, basis)
        record["scope"] = scope
        record["spec"] = dict(spec)
        if check_model_permission:
            record["check_model_permission"] = True
        if permission_reason:
            record["permission_reason"] = permission_reason
        if memory_wait:
            record["memory_wait"] = True
        if scope == ROOT:
            record["child_spec"] = dict(child_spec or spec)
        if origin:
            record["origin"] = origin
        self.records[record["id"]] = record
        self._save()
        self._arm(record)
        return dict(record)

    def _target(self, name: str):
        try:
            return self.manager.get(name)
        except Exception:  # noqa: BLE001 -- ManagerError: no such record
            return None

    def submit_resume(self, *, session: str, target: str, reason: str,
                      fallback: Optional[dict] = None,
                      fallback_child: Optional[dict] = None,
                      basis: Optional[dict] = None) -> dict:
        """File a request to resume the exited ``target``; ``fallback`` is
        the (root) spawn spec filed when the person declines or does not
        answer, ``fallback_child`` that spawn's ``child_spec``."""
        session = str(session or "").strip()
        target = str(target or "").strip()
        reason = clean_reason(reason)
        self._check_asker(session)
        if not target:
            raise GateRefused(400, "target (the exited session to resume) is required")
        if not reason:
            raise GateRefused(400, "reason is required: the person decides on it alone")
        if fallback is not None and not isinstance(fallback, dict):
            raise GateRefused(400, "fallback must be a session spec")
        found = self._target(target)
        if found is None:
            raise GateRefused(400, f"no session named {target!r}")
        if not found.exited:
            raise GateRefused(409, f"session {target!r} is running -- message it instead")
        if getattr(found, "held_at", None):
            raise GateRefused(409, f"session {target!r} is held: it wakes when it is "
                              "sent a message, so message it instead")
        self.reconcile()
        for row in self.records.values():
            if (row.get("kind") == RESUME and row.get("target") == target
                    and row.get("status") in OPEN):
                raise GateRefused(409, f"a resume request for {target} is already "
                                  f"pending ({row['id']})")
        record = self._record(RESUME, session, reason, basis)
        record["target"] = target
        record["target_cwd"] = getattr(getattr(found, "sdef", None), "cwd", "") or ""
        record["fallback"] = dict(fallback) if fallback else None
        if fallback and fallback_child:
            record["fallback_child"] = dict(fallback_child)
        self.records[record["id"]] = record
        self._save()
        self._arm(record)
        return dict(record)

    # ------------------------------------------------------------------ #
    # reading
    # ------------------------------------------------------------------ #
    def reconcile(self) -> None:
        """Close the pending resume requests whose target came back."""
        changed = []
        for row in self.records.values():
            if row.get("kind") != RESUME or row.get("status") != PENDING:
                continue
            found = self._target(row.get("target") or "")
            if found is not None and not found.exited:
                self._clear(row["id"])
                self._mark(row, MOOT, "daemon")
                row["note"] = f"session {row.get('target')} is running again"
                changed.append(row)
        for row in changed:
            self._tell(row)
        if changed:
            self._save()

    def list(self) -> List[dict]:
        self.reconcile()
        rows = sorted(self.records.values(),
                      key=lambda r: (r.get("status") not in OPEN, r.get("requested_at") or ""))
        return [dict(r) for r in rows]

    def get(self, rid: str) -> Optional[dict]:
        self.reconcile()
        row = self.records.get(rid)
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------ #
    # the settlement
    # ------------------------------------------------------------------ #
    def _pending(self, rid: str, kind: Optional[str] = None) -> dict:
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            raise GateRefused(409, "no pending spawn request with that id")
        if kind is not None and row.get("kind") != kind:
            raise GateRefused(400, f"request {rid} is a {row.get('kind')} request")
        return row

    def _failed(self, rid: str, kind: Optional[str] = None) -> dict:
        row = self.records.get(rid)
        if row is None or row.get("status") != FAILED:
            raise GateRefused(409, "no failed spawn request with that id")
        if kind is not None and row.get("kind") != kind:
            raise GateRefused(400, f"request {rid} is a {row.get('kind')} request")
        return row

    def _reopen(self, row: dict) -> None:
        """A ``failed`` request back to ``pending`` so the person can answer
        it again (claunch-kt9tq): the create or resume that failed is kept in
        ``failures``, and nothing of the failed answer stays on the row. No
        timer is armed -- the caller answers it at once (retry) or holds it
        for the form (manual), and a reopened request must not be created by
        a clock the person never saw restart."""
        failures = list(row.get("failures") or [])
        failures.append({"error": row.get("error") or "", "at": row.get("decided_at") or "",
                         "by": row.get("decided_by") or "",
                         "created_as": row.get("created_as") or ""})
        row["failures"] = failures
        for key in ("error", "decided_by", "decided_at", "told", "on_created", "created",
                    "hold", "held_at", "held_by", "opened"):
            row.pop(key, None)
        row["status"] = PENDING
        row["reopened_at"] = _stamp()

    async def retry(self, rid: str, *, decided_by: str = "web") -> dict:
        """Answer a ``failed`` request again the way it was answered: the
        session is created once more (in the place the failed create aimed
        at -- top-level or under the asker) or the target is resumed once
        more. A create that fails again settles ``failed`` again, and can be
        retried again (claunch-kt9tq)."""
        row = self._failed(rid)
        self._clear(rid)
        as_child = row.get("created_as") == CHILD if row.get("created_as") else \
            row.get("scope") == CHILD
        self._reopen(row)
        if row.get("kind") == RESUME:
            # The target may have come back since the resume failed (someone
            # relaunched it by hand). reconcile() closes the reopened row moot
            # then, and that is the answer -- not the 409 approve() would give
            # for a request that is no longer pending.
            self.reconcile()
            if row.get("status") == MOOT:
                return dict(row)
            return await self.approve(rid, decided_by=decided_by)
        return await self._create_from(row, decided_by, as_child=as_child,
                                       setup=SETUP_APPROVED)

    @staticmethod
    def _mark(row: dict, status: str, decided_by: str) -> None:
        row["status"] = status
        row["decided_by"] = decided_by
        row["decided_at"] = _stamp()
        # Every settlement ends a manual hold: the clock pause exists only
        # while the request is still waiting (claunch-uzo40).
        row.pop("hold", None)

    def _finish(self, row: dict) -> dict:
        self._tell(row)
        self._save()
        return dict(row)

    async def approve(self, rid: str, *, decided_by: str = "web") -> dict:
        """Create the session (spawn) or respawn the target (resume)."""
        self.reconcile()
        row = self._pending(rid)
        self._clear(rid)
        if row.get("kind") == RESUME:
            row["status"] = RESUMING
            try:
                await self.manager.respawn_async(row["target"])
            except Exception as exc:  # noqa: BLE001 -- reported to the asker
                self._mark(row, FAILED, decided_by)
                row["error"] = str(exc) or type(exc).__name__
            else:
                self._mark(row, APPROVED, decided_by)
            return self._finish(row)
        return await self._create_from(row, decided_by, as_child=row.get("scope") == CHILD,
                                       setup=SETUP_APPROVED)

    async def _create_from(self, row: dict, decided_by: str, *, as_child: bool,
                           setup: str) -> dict:
        """Create the session of the spawn request ``row``: top-level from
        ``spec``, or under the asker (``spec`` of a child request, the
        ``child_spec`` of a root one)."""
        row["status"] = CREATING
        row["setup"] = setup
        row["created_as"] = CHILD if as_child else ROOT
        if self._create is None:
            self._mark(row, FAILED, decided_by)
            row["error"] = "this daemon cannot create sessions from the gate"
            return self._finish(row)
        spec = row["spec"] if row.get("scope") == CHILD or not as_child else (
            row.get("child_spec") or row["spec"])
        try:
            status, payload = await self._create(dict(spec), row["session"], row)
        except Exception as exc:  # noqa: BLE001 -- reported to the asker
            status, payload = 500, {"error": str(exc) or type(exc).__name__}
        if 200 <= status < 300 and payload.get("name"):
            self._mark(row, APPROVED, decided_by)
            row["created"] = payload["name"]
            if "on_created" in payload:
                row["on_created"] = payload["on_created"]
        elif 200 <= status < 300 and payload.get("pending") and row.get("memory_wait"):
            # Refused for memory, and this request now holds the wait
            # (:meth:`mark_memory_wait`): nothing is settled, the clock
            # re-checks it, and the person may still approve it.
            self._save()
            return dict(row)
        else:
            self._mark(row, FAILED, decided_by)
            row["error"] = str(payload.get("error") or f"HTTP {status}")
        return self._finish(row)

    def reject(self, rid: str, *, decided_by: str = "web") -> dict:
        """Nothing is created. A ``failed`` request is rejected the same way
        (claunch-kt9tq): it stays on the person's Waiting on you list until it
        is retried, taken by hand or dropped, and this is the drop."""
        self.reconcile()
        row = self.records.get(rid)
        if row is not None and row.get("status") == FAILED:
            self._reopen(row)
        row = self._pending(rid)
        self._clear(rid)
        self._mark(row, REJECTED, decided_by)
        return self._finish(row)

    def manual(self, rid: str, *, decided_by: str = "web") -> dict:
        """The person takes the spawn over in the New session form (root)
        or the spawn child form (child). The reply carries ``spec`` for the
        form to be seeded with.

        The request stays open with its clock paused (:data:`HOLD_MANUAL`):
        closing the form without creating anything leaves the card up, and
        pressing Manual again hands the same spec back to reopen it. The
        asker is told the take-over is not an answer, and is told the
        outcome when the request really ends (claunch-uzo40)."""
        self.reconcile()
        failed = self.records.get(rid)
        if failed is not None and failed.get("status") == FAILED:
            # A request whose create failed can still be taken over by hand
            # (claunch-kt9tq): it reopens, held, and the form's create links
            # back to it as for any held request.
            self._failed(rid, SPAWN)
            self._reopen(failed)
        row = self._pending(rid, SPAWN)
        if row.get("hold") == HOLD_MANUAL:
            return dict(row)      # already taken over: no second note, same spec
        self._clear(rid)
        row["hold"] = HOLD_MANUAL
        # Two facts, not one: the hold is the PAUSE, and this is that the form
        # is out there. `+5 min` ends the pause and is not the form's answer,
        # so the open form has to stay linkable afterwards
        # (claunch-uzo40.1).
        row["opened"] = _stamp()
        row["held_at"] = _stamp()
        row["held_by"] = decided_by
        row["setup"] = SETUP_CUSTOM
        row["created_as"] = CHILD if row.get("scope") == CHILD else ROOT
        self._announce(row)
        self._save()
        return dict(row)

    def spawn_instead(self, rid: str, *, decided_by: str = "web") -> dict:
        """A resume request answered with a new session instead."""
        self.reconcile()
        failed = self.records.get(rid)
        if failed is not None and failed.get("status") == FAILED:
            # A resume that failed can still be answered with a new session
            # (claunch-kt9tq).
            self._failed(rid, RESUME)
            self._reopen(failed)
        row = self._pending(rid, RESUME)
        return self._resume_to_spawn(row, SPAWNED, decided_by)

    def _resume_to_spawn(self, row: dict, status: str, decided_by: str) -> dict:
        self._clear(row["id"])
        self._mark(row, status, decided_by)
        if row.get("fallback"):
            follow = self.submit_spawn(
                session=row["session"], spec=row["fallback"],
                child_spec=row.get("fallback_child"),
                reason=row.get("reason") or "", basis=row.get("basis"),
                origin=row["id"])
            row["followup"] = follow["id"]
        return self._finish(row)

    def link(self, rid: str, created: str, created_as: Optional[str] = None) -> dict:
        """The manual form created ``created`` for the request ``rid``.

        This is what ends a hold: the request settles ``approved`` with
        ``setup: custom`` and the asker learns the session's name. A request
        the person never took over cannot be linked.

        ``created_as`` is the form tab the person created it from -- ``root``
        (New session) or ``child`` (Spawn child, under the asker). The form
        offers both whatever the request's ``scope`` (claunch-oaxni), so it
        overrides the scope's guess :meth:`manual` wrote; omitted, that guess
        stands.

        A form the person opened stays linkable after ``+5 min`` put the
        clock back on (:meth:`extend`): that button restarts the countdown,
        it does not answer the form. Without this the two paths raced — the
        extend cleared the hold, the link was refused 409, and the deadline
        went on to create a SECOND session beside the one the form made
        (claunch-uzo40.1)."""
        self.reconcile()
        row = self._pending(rid, SPAWN)
        if row.get("hold") != HOLD_MANUAL and not row.get("opened"):
            raise GateRefused(409, "no manual spawn request with that id")
        if row.get("created"):
            raise GateRefused(409, f"request {rid} is already linked to {row['created']}")
        created = str(created or "").strip()
        if not created:
            raise GateRefused(400, "session (the created session) is required")
        if created_as is not None and created_as not in SCOPES:
            raise GateRefused(400, f"created_as must be one of {', '.join(SCOPES)}")
        # An extended request has a live timer; the answer is here now.
        self._clear(rid)
        if created_as is not None:
            row["created_as"] = created_as
        row["created"] = created
        row["created_at"] = _stamp()
        row["setup"] = SETUP_CUSTOM
        self._mark(row, APPROVED, row.get("held_by") or "web")
        return self._finish(row)

    def extend(self, rid: str, *, decided_by: str = "web") -> dict:
        """Push the deadline out by :data:`EXTENSION`; nothing settles.

        On a request the person took over by hand this is also the way back
        to the clock: the hold is cleared and the countdown starts again,
        five minutes out (claunch-uzo40). What it does NOT clear is the fact
        that the form is open — the request stays linkable until it really
        settles (claunch-uzo40.1)."""
        row = self._pending(rid)
        now = _now()
        row.pop("hold", None)
        row.pop("held_at", None)
        row.pop("held_by", None)
        current = _parse(row.get("deadline")) or now
        row["deadline"] = _stamp(max(current, now) + timedelta(seconds=EXTENSION))
        row["extensions"] = int(row.get("extensions") or 0) + 1
        row["extended_at"] = _stamp(now)
        row["extended_by"] = decided_by
        self._save()
        self._arm(row)
        return dict(row)

    def withdraw(self, rid: str, *, session: str) -> dict:
        row = self._pending(rid)
        if str(session or "") != row.get("session"):
            raise GateRefused(403, f"only {row.get('session') or 'the asker'} can withdraw {rid}")
        self._clear(rid)
        self._mark(row, WITHDRAWN, str(session))
        self._save()
        return dict(row)

    def _tell(self, row: dict) -> None:
        """A settled request: the operator's feed line, then the asker's."""
        if self.on_settle is not None:
            try:
                self.on_settle(dict(row))
            except Exception:  # noqa: BLE001 -- the answer stands without the line
                log.exception("spawn request %s: on_settle failed", row.get("id"))
        self._announce(row)

    def _announce(self, row: dict) -> None:
        """Tell the asking session what just happened to its request.

        Separate from :meth:`_tell` because a manual take-over is not a
        settlement: it goes to the asker's terminal without a feed line that
        would read as "answered" (claunch-uzo40)."""
        if self._notify is None or not row.get("session"):
            return
        try:
            row["told"] = bool(self._notify(row["session"], outcome_message(row)))
        except Exception:  # noqa: BLE001 -- the answer stands without the note
            log.exception("could not tell %s about spawn request %s",
                          row.get("session"), row.get("id"))
            row["told"] = False


def path(base: Optional[Path] = None) -> Path:
    from . import paths

    return (Path(base) if base is not None else paths.daemon_dir()) / FILE
