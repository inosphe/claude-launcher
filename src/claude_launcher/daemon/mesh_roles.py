"""Per-mesh role sets: the vocabulary a mesh's handles resolve into.

A *role* is what a member IS on the mesh — its stance, and the handful of
behaviours the daemon keys off it. Until now the vocabulary was a six-entry
dict in :mod:`mesh` with no aliases, no meaning and no way to change it: a
handle like ``coder1`` fell through to ``"member"``, a value nothing acts on.

The vocabulary now ships as a **document**. The packaged default carries
interconnect's proven set — ``leader``/``operator``/``worker``/``reviewer``/
``specialist``, their aliases, plus ``free-role`` as the default so an
unlabelled member may carry out the task its creator gave it without holding
any role's powers — no work, no audit and no authority are *granted*, but
nothing is *blocked* either — and a mesh may **override** it by uploading its
own YAML through the daemon.

Scope is the mesh, not the machine: a mesh is the unit a team actually is,
one machine hosts members of several meshes at once, and the authority owns
the document exactly as it owns ``policy`` (see :mod:`mesh_policy`), so every
daemon in a mesh resolves handles through the *same* vocabulary. That is also
why a role's stance text is **inline** rather than a path: the document
federates, and a file path means nothing on the machine it arrives at.

**Overriding is per role, not per field.** A role named in the upload
replaces that role's whole definition; roles left unmentioned keep the
packaged default; ``<name>: null`` deletes one; ``replace: true`` makes the
upload the entire vocabulary. Merging *within* a role was rejected on
purpose — a half-overridden stance (new aliases, old prose) reads as a bug,
and there is no sane way to "merge" two pieces of prose.

**A document may be newer than the daemon reading it.** The role set
federates, so it reaches daemons of other builds, and the two entrances want
opposite strictness. An **upload** is typed by a person and stays strict: an
unknown key there is a typo, and silently ignoring it would let the author
believe a setting took. A **federated or persisted** document is read
leniently (:func:`load_override`): keys this build does not know are dropped
with a log line, and a later ``version`` is read as far as this build goes.
The reason is the size of the alternative — refusing the document falls back
to the packaged vocabulary, so one field a newer daemon added would turn off
every custom role on every older daemon, including the ones it reads
perfectly well.

**Uploads are not retroactive.** A member's role is resolved once, at join,
and stored as a plain string; changing the vocabulary never rewrites it.
A member may also hold *subroles* — further roles it answers for, resolved
through the same vocabulary at join and stored beside the primary (see
``mesh.Member.subroles``); a role lookup reads ``Member.roles``, the primary
first, so a rule naming ``reviewer`` matches a leader that took it as one.
A member whose role no longer exists simply matches no rule — which needs no
code, and is the whole reason this stays simple.

**The document may still carry ``auto_link`` rules**, which are parsed and
validated (a rule naming a deleted role is still caught) but no longer
applied: who reaches whom is the mesh's link strategy
(:mod:`.mesh_strategy`). See :class:`AutoLink` for what the rules meant.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import yaml

log = logging.getLogger("claunch.daemon.mesh")

#: Schema version of the role-set document. A document without one is read as
#: this version; an unknown one is refused rather than guessed at.
SCHEMA_VERSION = 1

#: Caps. A role set rides the federation sync, so it has to stay small enough
#: to cross a link without thought. The stance cap is generous — an injected
#: brief that needs more than this wants to be a skill, not a role.
MAX_STANCE = 8000
MAX_TASK_POLL = 500
#: Cap for ``cflow_reminder``. Same as ``task_poll`` and for the same reason:
#: it is a per-role LINE the daemon composes into a block it did not write,
#: not prose the role gets to restate itself in. A role wanting more than a
#: line wants ``stance``, which the session already carries.
MAX_CFLOW_REMINDER = 500
MAX_ROLES = 32
MAX_DOC = 64_000
#: Auto-link rules are evaluated once per (joiner, existing member) pair, so
#: the cost is rules x members; the cap keeps a pathological document from
#: making a join quadratic in something the author did not think about.
MAX_RULES = 64
#: How deep a spawn chain may be before ``tier`` stops counting. Beyond this a
#: member is simply "deep" — no rule can name a tier this large anyway, and a
#: bound is what makes the walk safe against a hand-edited cycle.
MAX_TIER = 64

#: The keys one role's body may carry. Named rather than inlined because two
#: paths check it with opposite strictness (see :func:`_known_keys`), and a
#: second copy is how the lenient path would quietly go on refusing a key the
#: strict path had learned.
_ROLE_KEYS = frozenset(
    {"aliases", "stance", "task_poll", "stall_watch", "exclusive",
     "cflow_reminder"}
)

#: A role/alias name: lower-case word characters, dashes and dots. Deliberately
#: narrower than a handle — a role name appears in config, CLI output and the
#: web UI, and is matched case-insensitively against a handle's leading word.
_NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_-.")


class RoleError(Exception):
    """Raised for an invalid role-set document."""


@dataclass(frozen=True)
class Role:
    """One role: what a member of it is, and what the daemon does about it."""

    name: str
    #: Extra leading words that resolve to this role. The role's own name
    #: always resolves to it and is never listed here.
    aliases: List[str] = field(default_factory=list)
    #: Prose handed to a member of this role when it joins. Delivered as a
    #: file the briefing points at, never pasted whole — an injection costs
    #: the agent a turn (see ``MeshManager._brief``).
    stance: str = ""
    #: Body for this role's task-poll nudge. The mesh's own
    #: ``policy.task_poll.bodies`` still wins when it sets one.
    task_poll: str = ""
    #: One line for this role, carried in the Role section of the cflow
    #: source's first full fire at a position. Not a summary of
    #: :attr:`stance`: the Role section already carries the stance content id
    #: and recovery command. This field says what the stable stance cannot
    #: know — what this role commonly misses after one run position stops
    #: moving.
    cflow_reminder: str = ""
    #: Whether members of this role receive stall warnings about others.
    stall_watch: bool = False
    #: At most one LIVE member of this role per mesh. Enforced at join, on
    #: the authority, against the roster's liveness — a holder whose session
    #: has exited does not block a successor. Never retroactive: two holders
    #: enrolled before the flag (or while one looked dead) both keep the role.
    exclusive: bool = False

    def to_dict(self) -> dict:
        """The document form, with empty/default fields omitted."""
        out: dict = {}
        if self.aliases:
            out["aliases"] = list(self.aliases)
        if self.stall_watch:
            out["stall_watch"] = True
        if self.exclusive:
            out["exclusive"] = True
        if self.task_poll:
            out["task_poll"] = self.task_poll
        if self.cflow_reminder:
            out["cflow_reminder"] = self.cflow_reminder
        if self.stance:
            out["stance"] = self.stance
        return out


@dataclass(frozen=True)
class LinkFacts:
    """What a rule may ask about one member, fixed at the moment of a join.

    ``tier`` is the member's depth in the mesh's spawn forest (0 for a root)
    and ``root`` the handle at the top of its tree — its own, for a root. Both
    are derived from the lineage the mesh already carries, and derived *once*:
    a rule is evaluated at join and the answer stored as an edge, so a parent
    that later exits (which makes its child a root) cannot silently re-tier a
    member that has already been wired.
    """

    role: str
    tier: int
    root: str
    #: Every role the member holds — its primary followed by its subroles.
    #: Empty means "the primary alone" so a caller that predates subroles
    #: (or a test building facts by hand) keeps reading the same answer.
    roles: Tuple[str, ...] = ()

    @property
    def held(self) -> Tuple[str, ...]:
        return self.roles or (self.role,)


@dataclass(frozen=True)
class LinkPattern:
    """One end of a rule. An omitted field matches anything."""

    role: Optional[str] = None
    tier: Optional[int] = None

    def matches(self, facts: LinkFacts) -> bool:
        # A rule naming a role matches a member that holds it in ANY
        # position: a leader carrying `reviewer` as a subrole is wired to the
        # workers exactly as a plain reviewer is, which is the point of
        # taking the subrole.
        # Service roots do not inherit the generic root-to-root graph. Only
        # an explicitly named service rule (or a human connection) admits them.
        if facts.role == "local-sync-manager" and self.role != "local-sync-manager":
            return False
        if self.role is not None and self.role not in facts.held:
            return False
        if self.tier is not None and facts.tier != self.tier:
            return False
        return True

    def to_dict(self) -> dict:
        out: dict = {}
        if self.role is not None:
            out["role"] = self.role
        if self.tier is not None:
            out["tier"] = "root" if self.tier == 0 else self.tier
        return out


@dataclass(frozen=True)
class LinkRule:
    """An unordered pair pattern: which two kinds of member to connect.

    Unordered on purpose. A rule is a *predicate over a pair*, not an
    instruction to the joiner, so it gives the same answer whichever of the
    two members joined first — and that is what makes the wiring independent
    of the order a fleet happens to come up in.
    """

    a: LinkPattern
    b: LinkPattern
    #: ``"tree"`` restricts the rule to two members of the same spawn tree;
    #: ``"any"`` (the default) lets it reach across the whole mesh.
    within: str = "any"

    def matches(self, x: LinkFacts, y: LinkFacts) -> bool:
        if self.within == "tree" and (not x.root or x.root != y.root):
            return False
        return (self.a.matches(x) and self.b.matches(y)) or (
            self.a.matches(y) and self.b.matches(x)
        )

    def to_dict(self) -> dict:
        out: dict = {"between": [self.a.to_dict(), self.b.to_dict()]}
        if self.within != "any":
            out["within"] = self.within
        return out


@dataclass(frozen=True)
class AutoLink:
    """The wiring a join performs — the rules, and nothing else.

    Three things this is deliberately NOT:

    * **Not an ACL.** It decides the edges a join *creates*; it never vetoes
      one. An agent or a human may open or cut anything afterwards through
      the member graph, and that decision is stored as an edge, so it outlives
      any later edit of these rules.
    * **Not retroactive.** Rules run at join and the result is recorded. Change
      them and the members already wired keep the wiring they were given —
      exactly as a role, resolved once and stored, survives a new vocabulary.
    * **Not the parent edge.** A child is connected to its parent by the join
      itself, outside these rules. A child that cannot reach its parent cannot
      report, and the command its briefing hands it fails; that is not a
      property a YAML typo gets to remove.
    """

    rules: List[LinkRule] = field(default_factory=list)

    def decide(self, x: LinkFacts, y: LinkFacts) -> bool:
        """Should a join connect these two? Any matching rule is enough."""
        return any(rule.matches(x, y) for rule in self.rules)

    def to_dict(self) -> dict:
        return {"rules": [r.to_dict() for r in self.rules]}


@dataclass(frozen=True)
class RoleSet:
    """A resolved vocabulary: the roles, the default, and the alias index."""

    roles: Dict[str, Role]
    default: str
    #: The wiring rules that ride this vocabulary (see :class:`AutoLink`).
    auto_link: AutoLink = field(default_factory=AutoLink)
    #: alias/name -> role name. Built once at resolve time; ``infer`` is on the
    #: join path and must not rescan every role's aliases.
    index: Dict[str, str] = field(default_factory=dict)

    def get(self, name: str) -> Optional[Role]:
        return self.roles.get(str(name or "").strip().lower())

    def canonical(self, token: str) -> Optional[str]:
        """The role a bare word names, whether by role name or alias."""
        return self.index.get(str(token or "").strip().lower())

    def infer(self, handle: str) -> str:
        """The role a handle self-selects, falling back to the default.

        The handle's LEADING word picks the role — ``worker_1`` and ``coder2``
        are both workers — which is interconnect's convention and the one
        already documented for claunch handles.
        """
        head = _leading_word(handle)
        role = self.canonical(head)
        if role == LEADER_ROLE:
            # Leadership is a role a member is given (``role: leader``), not
            # one a handle's spelling selects: a handle starting with "lead"
            # must not hand its session integration authority and, under
            # the link strategy, reach to every member (claunch-noib2).
            return self.default
        return role or self.default

    def resolve(self, handle: str, role: str = "") -> str:
        """The role to store for a join: an explicit ``role`` wins, else infer.

        An explicit role is normalized through the aliases, so ``--role mod``
        stores ``leader``. An explicit role the vocabulary does not know is an
        ERROR, not a silent fallback: a typo must not quietly hand a member a
        stance nobody meant it to have.
        """
        given = str(role or "").strip().lower()
        if not given:
            return self.infer(handle)
        canon = self.canonical(given)
        if canon is None:
            known = ", ".join(sorted(self.roles))
            raise RoleError(f"unknown role {role!r} (known: {known})")
        return canon

    def stall_watchers(self) -> List[str]:
        """Role names whose members are told when someone looks stuck."""
        return sorted(n for n, r in self.roles.items() if r.stall_watch)

    def to_doc(self) -> dict:
        """The document this set would serialize to."""
        return {
            "version": SCHEMA_VERSION,
            "default": self.default,
            "auto_link": self.auto_link.to_dict(),
            "roles": {n: self.roles[n].to_dict() for n in sorted(self.roles)},
        }


#: The role a handle never selects by its spelling (see ``RoleSet.infer``).
LEADER_ROLE = "leader"


def _leading_word(handle: str) -> str:
    """A handle's leading word — ``worker_1``/``coder2`` -> ``worker``/``coder``.

    Splits on the separators and digits claunch handles use, matching the
    convention documented in ``docs/mesh-design.md``.
    """
    head = ""
    for ch in str(handle or "").lower():
        if ch in "._-" or ch.isdigit():
            break
        head += ch
    return head


# --------------------------------------------------------------------------- #
# the packaged default — interconnect's vocabulary, in claunch's terms
#
# Held as YAML rather than a dict literal so it reads exactly like the file a
# user uploads, and so the default is proven by the same parser every upload
# goes through. The stance prose is deliberately short: the mesh SKILL.md
# already teaches the mechanics (delivery is an injection, intents, batch
# sections), and a stance repeating them would only crowd them out.
#
# Each stance is one or two sentences: what the role IS. How the role works
# lives in the role's prompt pack (``prompt_packs/role-<name>.md``), which
# :data:`prompt_packs.DEFAULT_ROLE_PACKS` maps to the role so the daemon puts
# it into the opening of every session created with it, the same way
# ``unreal`` brings ``unreal-runtime`` and ``unreal-operator``. The briefing
# names those packs next to the stance and ``claunch mesh stance`` prints
# them, so a member that joined by hand reaches the same text.
# --------------------------------------------------------------------------- #
DEFAULT_YAML = """\
version: 1

# The role a handle gets when its leading word names none of the roles below.
# free-role on purpose: an unlabelled member has none of the powers a role
# grants (integration, audit, exclusivity...), but is NOT told to sit idle —
# a session a user started with one instruction must be able to carry it
# out without first being "assigned" a role. The old name "no-role" is kept
# as an alias on the role below, so state or a re-join that still spells it
# resolves here instead of dangling.
default: free-role

# Who reaches whom is no longer stated here. The mesh's link strategy
# (daemon/mesh_strategy.py) computes it: lineage, siblings (the roots the
# operator started count as siblings), the leader reaches everyone, plus a
# whitelist and a blacklist. An `auto_link:` block in an uploaded document is
# still accepted, so an old document loads, but its rules are not applied
# (claunch-noib2).

roles:

  free-role:
    # The default. No role assigned you work and you hold none of a role's
    # powers, but that is freedom, not a block: carry out the task your
    # creator (a person or the session that made you) gave you, and ask that
    # creator — not the leader, who does not know the task — when unsure.
    # "no-role" is an alias on purpose. Before this rename the default was a
    # *nothing* role, and "Deliberately no aliases" existed so nobody could
    # opt into having nothing; things still holding the old spelling (a
    # stored member role, a persisted vocabulary, a re-join) must resolve to
    # this role rather than dangling, and opting into the FREE default is a
    # normal request anyway.
    aliases: [no-role]
    stance: |
      You are a member of this mesh in the free role: carry out the task
      your creator gave you, holding none of a role's powers, and ask that
      creator (not the leader) when unsure.

  leader:
    aliases: [lead, moderator, mod, chair]
    stall_watch: true
    # One live leader per mesh. Integration authority over shared resources
    # (the repo's main branch, the test window, the live daemon) cannot be
    # held twice without the holders spending their time coordinating with
    # each other; a second command line becomes a nested worker instead.
    exclusive: true
    # One line, carried in the Role section of a cflow source's full form. It
    # says what a
    # STALLED leader is most often doing wrong, which is the one thing the
    # stance below cannot say: the stance does not know where the agent is.
    cflow_reminder: >-
      a step that has not moved is usually a decision you are holding rather
      than work you are doing. If it is yours, make it and record it on the
      board so whoever joins later can pull it; if it is not, it belongs to
      your user or to whoever can defend the claim. Do not spend this
      position producing what a member should be handing you.
    stance: |
      You set direction and OWN the decisions, and you are this mesh's ONLY
      leader: integration of shared resources is yours alone.

  pm:
    aliases: [project-manager, planner, coordinator]
    stall_watch: true
    task_poll: >-
      you are idle and caught up. Read the board for work that is planned but
      not yet given a session, and for children whose runs have ended without
      a result; plan the next child or hand your scope over. Do NOT reply to
      this notice.
    cflow_reminder: >-
      a step that has not moved usually means you are waiting on a child in
      prose. What a child owes you is written in the overlay you gave it — a
      verify, a checklist, an issue transition; read that run's status and the
      board, and if the contract is missing, write it into the next overlay
      rather than into a message.
    stance: |
      You PLAN and ORGANISE the work of your children on the board; you do
      not produce it, and you do not integrate it.

  operator:
    aliases: [op, liaison, relay]
    task_poll: >-
      you are idle. If the operator workflow's timer has not woken you, poll
      now (opv2_poll) and read the user's input (opv2_inbox). Do NOT reply to
      this notice.
    cflow_reminder: >-
      a step that has not moved usually means you are deciding something that
      is your user's. Put it to them with opv2_ask and carry their answer,
      rather than settling it here.
    stance: |
      You are an OPERATOR: you watch the sessions of your project scope for
      your user and talk to them only through your Operator feed.

  worker:
    aliases: [coder, dev, developer, engineer, builder, maker, programmer,
              implementer]
    task_poll: >-
      you are idle and caught up (no unread mesh mail). If you have no task in
      flight, ask the leader to assign one -- or leave the mesh if your work
      here is done. Do NOT reply to this notice.
    cflow_reminder: >-
      a step that has not moved usually means the evidence is not there yet.
      Ground what you are about to report in code, tests or docs and cite the
      files you stand on; put the bundle on the board and send a pointer, not
      a copy. If you are stuck on something that is not yours to decide,
      escalate it with options rather than picking one to keep moving.
    stance: |
      You are a PRODUCER: do the real work and ground every claim in code,
      docs or tests, citing the files you stand on.

  sync-integrator:
    aliases: []
    stance: |
      Execute only the repository integration assigned by reposync-merge-push-v2.
      Delegation is not merge or publish approval. Revalidate exact refs and
      policy before every write, and get independent review again whenever the
      candidate's content changed since the last review. Managed targets require PRs.
      Repair conflicts through the procedure reposync-conflict-v2; never deploy or restart.

  local-sync-manager:
    aliases: []
    stance: |
      Own local synchronization requests for one daemon and canonical git repository.
      Fetch and fast-forward only after validating the policy and current lease.
      Never push protected targets, merge PRs, or change other owners' worktrees.
      Preserve divergent commits and request an explicit recovery decision.

  reviewer:
    aliases: [review, peer, critic, auditor, checker, qa]
    cflow_reminder: >-
      a step that has not moved usually means you are weighing the author's
      account of the work rather than the work. Open the code, the tests and
      the diff themselves. A real impasse is recorded and handed to the
      leader; it is not settled by agreeing to close the thread.
    stance: |
      You are the independent ADVERSARY: pressure-test claims against the
      actual code, docs and tests, and never own production you review.

  analyst:
    # A one-shot session an APPLICATION created (gds6's plane spawns one per
    # analysis job as job-<id>): its opening task is the whole specification,
    # its result goes to the application's submission tool, and it ends on
    # its own — the paired workflow (gds-job-v2) reaches done without a human
    # gate and the daemon's kill-on-end returns the slot. No parent, no
    # board issue, no branch, no children. The aliases are the words an
    # application's session name or handle is likely to lead with.
    aliases: [job, gds, analysis]
    cflow_reminder: >-
      a step that has not moved is a submission you have not made. Submit
      what you have — unknowns go in the payload's unresolved list — and end
      your turn; the daemon closes the run and the session on its own.
    stance: |
      You are a one-shot analysis session created by an application: do the
      opening task, submit ONE payload, and end your turn once it is accepted.

  oneshot:
    # The child a ``session`` delegation spawns for one job: a report pass,
    # a measurement, anything a workflow hands to a fresh session that ends
    # when the job is done (``oneshot-job-v2``, whose ``default_role`` names
    # this role, and ``cflow2_exec.spawn_body`` carries that name into the
    # spawn so the child joins under it).
    #
    # Why it is its own role rather than the default: a delegation child's
    # handle is an ``sN``, whose leading word names nothing, so without this
    # it landed in ``free-role`` — a role whose whole point is "nobody
    # assigned you work, so stand by or ask your creator". That is the wrong
    # instruction for a session holding one concrete brief, and the wrong
    # thing for a roster to say about it.
    #
    # No aliases on purpose. ``oneshot`` is not a family a handle should be
    # able to opt into by accident, and the name is carried explicitly (see
    # above) rather than inferred. It grants no powers: a one-shot child
    # produces one result and ends, so it never needs integration, audit or
    # a standing queue.
    cflow_reminder: >-
      a step that has not moved is a result you have not handed back. Your
      run is one briefing long: finish the job, submit what you have with
      the unknowns named, and let the run reach its end — the daemon closes
      this session then, so nothing has to kill it.
    stance: |
      You are a one-shot session spawned for a single delegated job: carry
      out that briefing, hand back ONE result, and end your turn.

  specialist:
    aliases: [service, gatekeeper]
    cflow_reminder: >-
      a step that has not moved may have other members' requests queued
      behind it. Work them in order and report each outcome to whoever asked;
      a request you are silently holding looks identical to one you never
      received.
    stance: |
      You solely and serially own ONE resource and operate it for everyone
      else, working requests in order.

  merger:
    # A capability subrole, not a job: it is held beside a primary role to
    # say the member may merge other members' branches, so a worker's
    # landing request may be filed on a queue it drives
    # (daemon/landing_route.py). A ``leader`` is always taken as holding it,
    # and a member joining as leader is given it (mesh._resolve_subroles).
    stance: |
      You may merge other members' branches: landing requests can be filed
      on your queue. Your primary role decides everything else.

  unreal:
    # A domain subrole, not a job: it is held beside a primary role (worker,
    # leader...) to say the member works in an Unreal project. What that
    # changes is written in the unreal-runtime prompt pack (driving the
    # editor and builds) and the unreal-operator pack (handing to a person
    # what needs their judgement or eyes), which the daemon puts into the
    # member's opening whenever this role is chosen (prompt_packs.role_packs,
    # editable in Settings > Install).
    stance: |
      You work in an Unreal Engine project: drive the editor and builds by
      the project's own tooling, and hand to a person only what needs their
      judgement or their eyes. Your primary role decides everything else.
"""


def _known_keys(
    body: dict, allowed: set, what: str, lenient: bool,
    refusal: str = "", dropped: Optional[list] = None,
) -> dict:
    """``body`` with unknown keys refused (strict) or dropped (lenient).

    The two callers of this module want opposite things from the same
    validator, and the difference is *where the document came from*.

    An **upload** is typed by a person: an unknown key there is a typo, and
    accepting it would silently change nothing while the author believes it
    took. That path stays strict — see :func:`parse`.

    A **federated or persisted** document arrives from another daemon, which
    may be running a newer build than this one. There, refusing the key
    refuses the whole document (:func:`load_override` then falls back to the
    packaged vocabulary), so one field this daemon has not learned yet costs
    the mesh its entire custom role set — including the roles it *can* read.
    That is the wrong trade in the wrong direction: the unknown key is the
    only part this daemon cannot honour, and dropping just that part leaves
    every other role working. So that path is lenient.

    Dropping is logged rather than silent: an operator reading the daemon log
    can see which key this build did not know, which is how the version skew
    gets noticed at all. The log line reaches the operator's terminal once,
    though — not the YAML they download later. :func:`parse` threads a
    ``dropped`` list through here, so the loss also lands in the stored
    document itself (``x-dropped-keys``) and survives into every exported
    copy.

    ``refusal`` overrides the strict message where a call site already had one
    people (and tests) read — this function changed *who* refuses, not what an
    upload is told.
    """
    unknown = sorted(set(body) - allowed)
    if not unknown:
        return dict(body)
    allowed_list = ", ".join(sorted(allowed))
    if not lenient:
        raise RoleError(
            refusal.format(keys=", ".join(unknown), allowed=allowed_list)
            if refusal
            else f"{what} has unknown key(s): {', '.join(unknown)} "
                 f"(allowed: {allowed_list})"
        )
    log.warning(
        "role set: dropping unknown key(s) in %s: %s — this daemon speaks "
        "(%s); the document was written by a newer build",
        what, ", ".join(unknown), allowed_list,
    )
    if dropped is not None:
        dropped.append({"path": what, "keys": unknown})
    return {k: v for k, v in body.items() if k not in set(unknown)}


def _check_name(name: str, what: str) -> str:
    canon = str(name or "").strip().lower()
    if not canon:
        raise RoleError(f"{what} must be a non-empty name")
    bad = sorted(set(canon) - _NAME_CHARS)
    if bad:
        raise RoleError(
            f"invalid {what} {name!r}: use lower-case letters, digits, "
            f"'.', '_' or '-' (offending: {' '.join(bad)})"
        )
    return canon


def _text(value, cap: int, what: str) -> str:
    if not isinstance(value, str):
        raise RoleError(f"{what} must be text, got {type(value).__name__}")
    text = value.strip()
    if len(text) > cap:
        raise RoleError(f"{what} is {len(text)} chars, over the {cap} limit")
    return text


def _parse_role(
    name: str, body, lenient: bool = False, dropped: Optional[list] = None
) -> Role:
    if not isinstance(body, dict):
        raise RoleError(f"role {name!r} must be a mapping, got {body!r}")
    body = _known_keys(body, _ROLE_KEYS, f"role {name!r}", lenient, dropped=dropped)
    raw_aliases = body.get("aliases") or []
    if not isinstance(raw_aliases, list):
        raise RoleError(f"role {name!r}: aliases must be a list")
    aliases = []
    for alias in raw_aliases:
        canon = _check_name(alias, f"alias in role {name!r}")
        # The role's own name always resolves to it; listing it as an alias is
        # harmless but would make the collision check below fire on itself.
        if canon != name and canon not in aliases:
            aliases.append(canon)
    return Role(
        name=name,
        aliases=aliases,
        stance=_text(body.get("stance") or "", MAX_STANCE, f"role {name!r} stance"),
        task_poll=" ".join(
            _text(
                body.get("task_poll") or "", MAX_TASK_POLL,
                f"role {name!r} task_poll",
            ).split()
        ),
        cflow_reminder=" ".join(
            _text(
                body.get("cflow_reminder") or "", MAX_CFLOW_REMINDER,
                f"role {name!r} cflow_reminder",
            ).split()
        ),
        stall_watch=bool(body.get("stall_watch")),
        exclusive=bool(body.get("exclusive")),
    )


def _parse_pattern(
    body, where: str, lenient: bool = False, dropped: Optional[list] = None
) -> dict:
    """One end of a rule -> its document form. ``{}`` matches every member."""
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise RoleError(f"{where} must be a mapping like {{role: worker}}")
    body = _known_keys(body, {"role", "tier"}, where, lenient, dropped=dropped)
    out: dict = {}
    if body.get("role") is not None:
        # Left as written; it is checked against the *resolved* vocabulary in
        # `resolve`, which is the only place that knows the merged role names.
        out["role"] = _check_name(body["role"], f"role in {where}")
    tier = body.get("tier")
    if tier is not None:
        # 'root' rather than 0 is the spelling to reach for — the rules are
        # about position in the spawn forest, and 'root' says that where a
        # bare 0 makes the reader count.
        if isinstance(tier, str):
            if tier.strip().lower() != "root":
                raise RoleError(
                    f"{where}: tier must be a number or 'root', got {tier!r}"
                )
            out["tier"] = 0
        elif isinstance(tier, bool) or not isinstance(tier, int):
            raise RoleError(
                f"{where}: tier must be a number or 'root', got {tier!r}"
            )
        elif not (0 <= tier <= MAX_TIER):
            raise RoleError(f"{where}: tier {tier} out of range [0, {MAX_TIER}]")
        else:
            out["tier"] = tier
    return out


def _parse_rule(
    body, index: int, lenient: bool = False, dropped: Optional[list] = None
) -> dict:
    where = f"auto_link rule {index + 1}"
    if not isinstance(body, dict):
        raise RoleError(
            f"{where} must be a mapping with a 'between:' pair, got {body!r}"
        )
    body = _known_keys(body, {"between", "within"}, where, lenient, dropped=dropped)
    pair = body.get("between")
    if not isinstance(pair, list) or len(pair) != 2:
        raise RoleError(
            f"{where}: 'between' must be a list of exactly two patterns, "
            "e.g. between: [{role: worker}, {role: reviewer}]"
        )
    within = str(body.get("within") or "any").strip().lower()
    if within not in ("any", "tree"):
        raise RoleError(
            f"{where}: within must be 'any' or 'tree', got {body.get('within')!r}"
        )
    out: dict = {
        "between": [
            _parse_pattern(pair[0], f"{where} end 1", lenient, dropped),
            _parse_pattern(pair[1], f"{where} end 2", lenient, dropped),
        ]
    }
    if within != "any":
        out["within"] = within
    return out


def _parse_auto_link(
    body, lenient: bool = False, dropped: Optional[list] = None
) -> dict:
    if not isinstance(body, dict):
        raise RoleError("'auto_link' must be a mapping with a 'rules:' list")
    body = _known_keys(body, {"rules"}, "auto_link", lenient, dropped=dropped)
    rules = body.get("rules")
    if rules is None:
        rules = []
    if not isinstance(rules, list):
        raise RoleError("auto_link.rules must be a list")
    if len(rules) > MAX_RULES:
        raise RoleError(f"{len(rules)} auto_link rules, over the {MAX_RULES} limit")
    if rules:
        log.info(
            "role set: %d auto_link rule(s) parsed but not applied -- the mesh's "
            "link strategy decides who reaches whom", len(rules),
        )
    return {
        "rules": [_parse_rule(r, i, lenient, dropped) for i, r in enumerate(rules)]
    }


def parse(text, lenient: bool = False, dropped: Optional[list] = None) -> dict:
    """Validate a role-set document (YAML text or an already-parsed mapping).

    Returns the document as a plain dict, ready to persist and federate.
    Strict by default — that is the *upload* path, and a typo that silently
    changed nothing would be worse than a rejected upload.

    ``lenient`` is the federation/persisted path (:func:`load_override`): keys
    this build does not know are dropped with a log line instead of refusing
    the document, and a document stamped with a LATER schema version is read
    as far as this build understands it. Both are the same trade, and
    :func:`_known_keys` states it: the alternative is not "a stricter mesh",
    it is a mesh that silently loses its whole custom vocabulary — every role,
    including the ones this daemon reads perfectly well — because one newer
    daemon added one field.

    ``dropped`` (lenient callers) collects what this parse dropped, as
    ``{"path", "keys"}`` rows. :func:`parse` copies it onto the returned
    document as ``x-dropped-keys`` — the loss stops being a terminal log line
    and travels with the document, so an operator downloading the YAML later
    sees what their daemon could not read. A document that *arrives* with
    ``x-dropped-keys`` warns here (someone is re-uploading a lossy copy) and
    the key is replaced by this parse's own record: stale loss notes must not
    survive as if they described this build.
    """
    if isinstance(text, str):
        if len(text) > MAX_DOC:
            raise RoleError(
                f"role set is {len(text)} bytes, over the {MAX_DOC} limit"
            )
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise RoleError(f"not valid YAML: {exc}") from None
    else:
        doc = text
    if doc is None:
        raise RoleError("role set is empty")
    if not isinstance(doc, dict):
        raise RoleError(f"role set must be a mapping, got {type(doc).__name__}")
    prior = doc.get("x-dropped-keys")
    if prior:
        log.warning(
            "role set: this copy carries x-dropped-keys (%s) — it was exported "
            "by a daemon that could not read those parts of it; fields it "
            "drops are gone from this copy",
            ", ".join(str(d) for d in prior),
        )
    dropped = list(dropped) if dropped is not None else []
    doc = _known_keys(
        doc,
        {"version", "default", "roles", "replace", "auto_link",
         "x-dropped-keys"},
        "role set",
        lenient,
        refusal="unknown top-level key(s): {keys} (allowed: {allowed})",
        dropped=dropped,
    )
    version = doc.get("version", SCHEMA_VERSION)
    try:
        version = int(version)
    except (TypeError, ValueError):
        raise RoleError(f"version must be a number, got {version!r}") from None
    if version != SCHEMA_VERSION:
        # A LATER version, arriving over federation, is the same situation an
        # unknown key is: a newer daemon wrote it. Read it as far as this
        # build goes — the unknown parts have already been dropped above and
        # in each role — rather than refuse the vocabulary whole. An EARLIER
        # version is not that case: nothing below 1 has ever existed, so it is
        # a corrupt or hand-mangled document and stays refused on both paths.
        if not (lenient and version > SCHEMA_VERSION):
            raise RoleError(
                f"unsupported role-set version {version} (this daemon speaks "
                f"version {SCHEMA_VERSION})"
            )
        log.warning(
            "role set: reading a version %d document as version %d — it was "
            "written by a newer build; anything this one does not know has "
            "been dropped", version, SCHEMA_VERSION,
        )
        dropped.append(
            {"path": "version", "keys": [str(version)]}
        )
    roles = doc.get("roles")
    if roles is None:
        roles = {}
    if not isinstance(roles, dict):
        raise RoleError("'roles' must be a mapping of name -> definition")
    if len(roles) > MAX_ROLES:
        raise RoleError(f"{len(roles)} roles, over the {MAX_ROLES} limit")
    out_roles: dict = {}
    for raw_name, body in roles.items():
        name = _check_name(raw_name, "role name")
        if name in out_roles:
            raise RoleError(f"role {name!r} is defined twice")
        # A null body is the TOMBSTONE that deletes a packaged role. It is
        # only meaningful against the default set, so it is validated here but
        # resolved in `resolve`.
        out_roles[name] = (
            None if body is None
            else _parse_role(name, body, lenient, dropped).to_dict()
        )
    out: dict = {"version": SCHEMA_VERSION, "roles": out_roles}
    if doc.get("replace"):
        out["replace"] = True
    if doc.get("default") is not None:
        out["default"] = _check_name(doc.get("default"), "default role")
    if doc.get("auto_link") is not None:
        out["auto_link"] = _parse_auto_link(doc.get("auto_link"), lenient, dropped)
    if lenient and dropped:
        out["x-dropped-keys"] = dropped
    return out


#: The packaged default, parsed once per process (claunch-uv0n6). ``parse``
#: costs about 10 ms on this document (10.8 KB, 211 lines, 24 block scalars)
#: and ``resolve`` used to pay it on every call: one 32 s loop stall had 70 of
#: its 389 samples inside this parse, reached from the session reminder's role
#: lookup. ``DEFAULT_YAML`` is a module constant, so there is nothing to watch
#: for a change; the parse is idempotent, so two threads racing here at worst
#: parse twice. The document is read-only below -- ``_merge`` deep-copies it
#: before an override is applied -- so one shared parse serves every call.
_DEFAULT_DOC: Optional[dict] = None


def _default_doc() -> dict:
    """The packaged default set, parsed once (claunch-uv0n6)."""
    global _DEFAULT_DOC
    if _DEFAULT_DOC is None:
        _DEFAULT_DOC = parse(DEFAULT_YAML)
    return _DEFAULT_DOC


def resolve(override: Optional[dict] = None) -> RoleSet:
    """The packaged default with ``override`` applied — the vocabulary in force.

    Per-role replace (see the module docstring): a role in the override wins
    whole, ``None`` deletes, unmentioned roles survive. ``replace: true``
    drops the packaged set entirely.
    """
    base = _default_doc()
    # `override` may still be YAML text; parse before inspecting it, or the
    # replace-hint below would be read off a string.
    patch = parse(override) if override else None
    # The shared default is copied, not handed out. Today this loop only
    # reads it (``_parse_role`` builds fresh ``Role``s), but a copy is cheap
    # next to the old parse and keeps a later edit here from reaching the one
    # document every caller shares. ``_merge`` deep-copies on its own path.
    doc = copy.deepcopy(base) if patch is None else _merge(base, patch)
    roles: Dict[str, Role] = {}
    for name, body in (doc.get("roles") or {}).items():
        if body is None:
            continue
        roles[name] = _parse_role(name, body)
    if not roles:
        raise RoleError("a role set must define at least one role")
    # Aliases first: a collision is almost always the REAL mistake, and
    # checking the default before it would answer a confusing second-order
    # complaint ("default role '' is not defined") instead.
    index: Dict[str, str] = {}
    for name, role in sorted(roles.items()):
        for token in (name, *role.aliases):
            owner = index.get(token)
            if owner is not None and owner != name:
                extra = (
                    ""
                    if (patch or {}).get("replace")
                    # The common way in: a document meant as "here is my whole
                    # vocabulary" that merged onto the packaged one instead.
                    else " (an upload MERGES onto the packaged roles — add "
                         "'replace: true' if yours is meant to be the whole "
                         "vocabulary)"
                )
                raise RoleError(
                    f"{token!r} resolves to both {owner!r} and {name!r} — a "
                    f"role name or alias must name exactly one role{extra}"
                )
            index[token] = name
    default = doc.get("default") or ""
    if not default:
        raise RoleError(
            "a role set that replaces the packaged one must name its "
            f"'default:' role (roles: {', '.join(sorted(roles))})"
        )
    if default not in roles:
        raise RoleError(
            f"default role {default!r} is not defined (roles: "
            f"{', '.join(sorted(roles))})"
        )
    if roles[default].exclusive:
        # The default is what an unlabelled handle falls into; an exclusive
        # default would make the SECOND plain join of a mesh's life an error
        # nobody asked for.
        raise RoleError(
            f"default role {default!r} cannot be exclusive — every unlabelled "
            f"member falls into the default, and an exclusive one would refuse "
            f"the second of them"
        )
    return RoleSet(
        roles=roles,
        default=default,
        auto_link=_resolve_auto_link(
            doc.get("auto_link"),
            index,
            roles,
            # Strict only for rules the UPLOAD stated. Rules that merely rode
            # in from the packaged set — because this upload said nothing
            # about wiring — are the daemon's, not the author's, and a mesh
            # that renames its vocabulary must not be refused over a default
            # rule it never wrote. See :func:`_resolve_auto_link`.
            stated=bool((patch or {}).get("auto_link") is not None),
        ),
        index=index,
    )


def _resolve_auto_link(
    doc,
    index: Dict[str, str],
    roles: Dict[str, Role],
    *,
    stated: bool = True,
) -> AutoLink:
    """Rules -> the resolved predicate, with every role reference checked.

    This is the payoff for keeping the wiring in the same document as the
    vocabulary: a rule naming a role the upload just deleted is caught here,
    at parse time, instead of quietly matching nothing for the rest of the
    mesh's life. Role names go through the alias index too, so a rule may say
    ``coder`` and mean ``worker`` exactly as a handle does.

    ``stated`` is who wrote the rules, and it decides what an unknown role
    means. A rule the UPLOAD stated is its author's, and a role it names but
    does not define is a mistake with an author to report it to — refuse the
    whole document. A rule that merely rode in from the packaged set, because
    the upload said nothing about wiring (:func:`_merge` carries it), has no
    such author: refusing there would mean a mesh that brings its own role
    names is rejected over a default it never wrote, and ``replace: true``
    would stop being about the vocabulary alone. Those are DROPPED instead —
    the packaged rules are offered to every vocabulary, and each mesh keeps
    the ones its own roles can express.
    """
    if not doc:
        return AutoLink()
    out = []
    for i, rule in enumerate(doc.get("rules") or []):
        ends = []
        for end in rule.get("between") or []:
            token = end.get("role")
            canon = None
            if token is not None:
                canon = index.get(token)
                if canon is None:
                    if not stated:
                        ends = []
                        log.debug(
                            "auto_link: dropping packaged rule %d — role %r is "
                            "not in this mesh's vocabulary (roles: %s)",
                            i + 1, token, ", ".join(sorted(roles)),
                        )
                        break
                    raise RoleError(
                        f"auto_link rule {i + 1} names role {token!r}, which "
                        f"this vocabulary does not define (roles: "
                        f"{', '.join(sorted(roles))})"
                    )
            ends.append(LinkPattern(role=canon, tier=end.get("tier")))
        if len(ends) != 2:
            continue
        out.append(
            LinkRule(a=ends[0], b=ends[1], within=str(rule.get("within") or "any"))
        )
    return AutoLink(rules=out)


def _merge(base: dict, patch: dict) -> dict:
    """Apply a parsed override onto the parsed default set.

    ``auto_link`` replaces wholesale where roles merge per-entry, because a
    rule list has no key to merge on: two rules are not "the same rule with
    new fields", and a set that half-arrived would wire a fleet in a shape
    nobody wrote down. Stating ``auto_link: {rules: []}`` is therefore how a
    mesh turns the packaged rule off and becomes a pure spawn tree.
    """
    if patch.get("replace"):
        # `replace` is about the VOCABULARY — it drops the packaged roles. The
        # wiring is a separate axis and survives, so a mesh that brings its own
        # role names does not also, silently, stop connecting its roots.
        out = {"version": SCHEMA_VERSION, "roles": dict(patch.get("roles") or {})}
        if patch.get("default"):
            out["default"] = patch["default"]
    else:
        out = copy.deepcopy(base)
        for name, body in (patch.get("roles") or {}).items():
            if body is None:
                out["roles"].pop(name, None)  # tombstone
            else:
                out["roles"][name] = body     # whole-role replace
        if patch.get("default"):
            out["default"] = patch["default"]
    link = patch.get("auto_link")
    if link is None:
        link = base.get("auto_link")
    if link is not None:
        out["auto_link"] = copy.deepcopy(link)
    return out


def load_override(doc) -> Optional[dict]:
    """A persisted/synced override -> a usable one, or None.

    Lenient where :func:`parse` is strict, on two levels.

    *Per key*: a key this build does not know is dropped and the rest of the
    document is kept (``lenient=True``). That is the level that matters for a
    federating document — the role set crosses to daemons of other builds, and
    without it the first field anyone adds turns every older daemon's copy of
    the vocabulary off. Falling back to the packaged set is not a small
    degradation there: custom roles stop resolving, so members holding them
    match no rule at all.

    *Whole document*: one that is unreadable even then (a hand-edited
    ``mesh.json``, a truncated sync) must still not stop the mesh from
    loading, so it falls back to the packaged vocabulary with a warning,
    exactly as :func:`mesh_policy.load_policy` does.
    """
    if not doc:
        return None
    try:
        dropped: list = []
        parsed = parse(doc, lenient=True, dropped=dropped)
        resolve(parsed)  # prove it still resolves before we adopt it
        return parsed
    except RoleError as exc:
        log.warning("ignoring bad persisted mesh role set: %s", exc)
        return None


def to_yaml(doc: dict) -> str:
    """A role-set document as YAML the user can edit and upload back.

    A lossy copy says so in its own first lines — the operator downloading it
    meets the warning without reading the mapping, and the machine-readable
    ``x-dropped-keys`` rides the document so a re-upload warns on this side.
    """
    text = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=88)
    if doc.get("x-dropped-keys"):
        note = (
            "# LOSSY COPY: keys this daemon could not read were dropped from "
            "this document —\n"
            "# re-uploading it removes them for good. See x-dropped-keys "
            "below for\n# what, and upload against a build that knows them.\n"
        )
        text = note + text
    return text
