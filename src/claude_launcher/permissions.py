"""Which of claunch's entry actions an agent may take (``permissions``).

claunch has three doors that start *work* rather than observe it: importing a
work spec (the board, the mesh and the sessions), launching a fleet preset,
and registering a workspace. They are the person's actions — a fleet launch
creates children on profiles the person picked, and registering a directory
is vouching for it — but an agent can reach the same HTTP routes, and before
this table the answer was decided in each route on its own
(``daemon/fleet_api.py`` refused an agent outright while ``daemon/spec_api.py``
let it through). One axis, decided in two places, drifts.

The table lives in ``~/.claude-launcher/.claunch.yaml``::

    permissions:
      spec.import:        {agent: deny}
      spec.plan:          {agent: allow}
      fleet.launch:       {agent: deny}
      workspace.register: {agent: deny}
      milestone.verify.waive: {agent: deny}
      milestone.export:   {agent: deny}
      milestone.decision.answer: {agent: deny}
      milestone.run.stop.agent:  {agent: allow}
      milestone.decision.new:    {agent: deny}
      milestone.reject:          {agent: deny}

``milestone.verify.waive`` takes a milestone's verify item out of the play
check without running it (claunch-hj97k.1): that is a person's call, so an
agent may not make it unless a person allows it. Recording a check's result
(``verify record``) is not governed: the verifier session records its own.

``milestone.export`` is the gds6 milestone export: gds6 reopens the
milestone's ended scopes and records the export, so an agent may not call it
unless a person allows it.

``milestone.decision.answer`` and ``milestone.decision.new`` are the gds6 decision
verbs (``milestone gds6 decision``): an answer writes a person's choice onto a
card, and a new card puts a question in front of a person. Both write to the
real gds6 plane, so an agent may not call either unless a person allows it.

``milestone.run.stop.agent`` is ``milestone unlock stop --apply``
(claunch-5snza, gds6-0qw1.78): the calling agent session stops a gds6 delivery
run itself and reports it in the thread, instead of posting a card for a
person. The user's directive (th-9e6516 m-67ded38f) is that session agents act
and report, so it ships ``allow``; a person who wants the card path back sets
it to ``deny`` (the CLI then exits 9 without calling gds6, which cannot read
this table).

``milestone.reject`` is ``milestone gds6 reject --apply`` (claunch-ncqpn): it sends a
design round back to gds6, which closes the round and starts the next one. The
preview (no ``--apply``) only reads and is not governed. It is opened the same
way as the decision verbs: a person sets ``permissions.milestone.reject:
{agent: allow}`` in the config of the machine the scheduler session runs on.

Only the ``agent`` axis is governed. A person — a request with no actor
header, or the dashboard's cookie — is always allowed: this table asks what
an *agent* may do on its own, and a person's click is the thing an agent's
request is escalated to. That is why the work doors default to ``deny``.
``spec.plan`` is ``allow`` because a dry run writes nothing, so an agent may
prepare the work it will ask a person to import; ``milestone.run.stop.agent``
is ``allow`` by the user's directive above.

**An action the table does not name is denied.** The table is a list of the
exceptions a deployment granted, so a route added later starts closed and a
person has to open it on purpose. The reverse default — allow what is not
listed — would mean every new entry point is open until someone notices.

This is a policy, not a security boundary. The actor is what a request
declares about itself in ``X-Claunch-Actor`` (:mod:`daemon.actors`); the HTTP
layer has one shared token, so a caller that sets the header to ``user`` is
read as a person. What this table stops is an *honest* agent — a workflow
whose route reaches an entry point it was not meant to take — not a caller
that means to lie. Caller authentication is a separate concern
(claunch-e6iew leaves it out of scope on purpose).

The ``milestone.*`` rows can also be changed from the dashboard, Settings ▸
Milestone (``GET``/``POST /api/permissions/milestone``, claunch-4iggu). That
write is judged more narrowly than :func:`allows` judges a read: it takes a
dashboard login (the cookie) and no agent actor, so a token request is refused
even without the header — an agent must not open its own door, and every
session holds the token. It is still policy, not a boundary, for the reason
above. The write goes through :func:`set_agent` (``store.update``), which
rewrites the file and so drops YAML comments, as every Settings save does.
Each caller reads the table fresh (:func:`store.load`), so a change applies
without a daemon restart.

A malformed entry is read as ``deny`` rather than raising: the policy is
consulted on a path a request just took, and a YAML typo must not turn into a
500. :func:`problems` reports the typos so ``claunch validate`` and the tests
can name them.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from . import store

#: The actions the table governs, in the order the docs list them.
ACTIONS = (
    "spec.import",
    "spec.plan",
    "fleet.launch",
    "workspace.register",
    "milestone.verify.waive",
    "milestone.export",
    "milestone.decision.answer",
    "milestone.run.stop.agent",
    "milestone.decision.new",
    "milestone.reject",
)

#: The default per action when the config's ``permissions`` block is absent
#: or leaves the action out. Narrower than claunch behaved before this table
#: existed (an agent could import); ``spec.plan`` stays open because a plan
#: is a dry run and refuses before anything is written.
DEFAULTS: Dict[str, str] = {
    "spec.import": "deny",
    "spec.plan": "allow",
    "fleet.launch": "deny",
    "workspace.register": "deny",
    "milestone.verify.waive": "deny",
    "milestone.export": "deny",
    "milestone.decision.answer": "deny",
    "milestone.run.stop.agent": "allow",
    "milestone.decision.new": "deny",
    "milestone.reject": "deny",
}

#: What an action the table does not name at all answers. Named separately
#: from :data:`DEFAULTS` because the two can diverge: a listed action keeps
#: its documented default, while an *unlisted* action is an entry point
#: nobody has decided about, and that starts closed.
UNLISTED = "deny"

#: The one actor axis the table judges.
AXIS = "agent"

VALUES = ("allow", "deny")


def _block(doc: Optional[dict] = None) -> dict:
    raw = (doc if doc is not None else store.load()).get("permissions")
    return raw if isinstance(raw, dict) else {}


#: What :func:`_entry` answers for a row the config wrote but that cannot be
#: read as an answer. Distinct from ``None`` (the action is not named at all)
#: because the two must judge differently: a missing row falls back to the
#: action's documented default, while a *malformed* row is a typo and reads as
#: deny whatever that default is. Collapsing them was a real defect
#: (claunch-8v7or): with ``spec.plan: {agent: alow}`` the typo inherited the
#: ``allow`` default and the agent was let through.
MALFORMED = "malformed"

UNSET = "unset"


def _entry(block: dict, action: str) -> str:
    """How the block answers for ``action``: a value from :data:`VALUES`,
    :data:`MALFORMED`, or :data:`UNSET`.

    ``UNSET`` means the block does not name the action at all — the shipped
    default decides. ``MALFORMED`` means the block named it but the row cannot
    be read as an ``allow``/``deny`` answer (it is not a mapping, it gives no
    ``agent`` value, that value is not a string, or it is a string that is
    neither of the two). A typo is a person trying to write something and
    failing, so it takes the closed direction rather than whatever the action
    happened to default to.
    """
    if action not in block:
        return UNSET
    row = block.get(action)
    if not isinstance(row, dict):
        return MALFORMED
    value = row.get(AXIS)
    if not isinstance(value, str):
        return MALFORMED
    value = value.strip().lower()
    return value if value in VALUES else MALFORMED


def table(doc: Optional[dict] = None) -> Dict[str, str]:
    """Every action mapped to the value in force.

    The config's own value where it has a usable one; :data:`DEFAULTS` where
    the block does not name the action; and ``deny`` where it names it with
    something :func:`problems` will report. An action outside :data:`ACTIONS`
    is never a key here.
    """
    block = _block(doc)
    out: Dict[str, str] = {}
    for action in ACTIONS:
        value = _entry(block, action)
        if value == UNSET:
            value = DEFAULTS[action]
        elif value == MALFORMED:
            value = "deny"
        out[action] = value
    return out


def allows(action: str, actor: Optional[dict],
           doc: Optional[dict] = None) -> Tuple[bool, str]:
    """``(allowed, why)`` for ``actor`` taking ``action``.

    A person is always allowed; the table decides the ``agent`` axis alone.
    ``why`` is written for the agent that will read it: what was refused, and
    the config key that would allow it.
    """
    kind = (actor or {}).get("kind")
    if kind != AXIS:
        return True, ""
    block = _block(doc)
    value = _entry(block, action)
    if value == UNSET:
        if action not in ACTIONS:
            return False, (
                f"{action!r} is not in the permissions table; an action the "
                f"table does not name is denied to an agent (permissions."
                f"{action}: {{agent: allow}} to open it)"
            )
        value = DEFAULTS[action]
    elif value == MALFORMED:
        return False, (
            f"permissions.{action}.agent is not one of "
            f"{', '.join(VALUES)}, so it reads as deny — an unreadable entry "
            f"must not open anything (fix the value in "
            "~/.claude-launcher/.claunch.yaml, or set "
            f"'permissions.{action}: {{agent: allow}}' on purpose)"
        )
    if value == "allow":
        return True, ""
    return False, (
        f"{action} is a person's action and permissions.{action}.agent is "
        f"deny — this is refused to an agent. Ask the user to do it, or set "
        f"'permissions.{action}: {{agent: allow}}' in "
        "~/.claude-launcher/.claunch.yaml"
    )


#: Where the value in force for an action comes from (:func:`rows`): the
#: shipped default, the config's own row, or a row :func:`problems` reports
#: (read as deny).
SOURCE_DEFAULT = "default"
SOURCE_CONFIG = "config"
SOURCE_MALFORMED = "malformed"


def rows(prefix: str = "", doc: Optional[dict] = None) -> List[dict]:
    """One row per governed action whose name starts with ``prefix``: the
    value in force, the shipped default, where the value comes from, and the
    config's raw row (``None`` when it names nothing).

    The Settings ▸ Milestone tab draws these (claunch-4iggu). ``value`` is
    :func:`table`'s answer, so a malformed row reads ``deny`` here as it does
    in :func:`allows`.
    """
    block = _block(doc)
    in_force = table(doc)
    out: List[dict] = []
    for action in ACTIONS:
        if not action.startswith(prefix):
            continue
        entry = _entry(block, action)
        source = (SOURCE_DEFAULT if entry == UNSET
                  else SOURCE_MALFORMED if entry == MALFORMED
                  else SOURCE_CONFIG)
        out.append({
            "action": action,
            "value": in_force[action],
            "default": DEFAULTS[action],
            "source": source,
            "raw": block.get(action) if action in block else None,
        })
    return out


class WriteError(ValueError):
    """A write :func:`set_agent` refuses before touching the config."""


def set_agent(action: str, value: str) -> dict:
    """Write ``permissions.<action>.agent = value`` through :func:`store.update`.

    Only that one value changes: the block's other rows, the row's other keys
    and every other key of the document are carried over as :func:`store.load`
    read them. The store rewrites the whole file (``yaml.safe_dump``), so YAML
    comments in it are not kept — the same as every other Settings save
    (claunch-4iggu, DECISION d-comments). Returns the saved document.

    Who may call this is the caller's question: the HTTP route admits a person
    at a dashboard login only (``daemon.api._person_refusal``).
    """
    if action not in ACTIONS:
        raise WriteError(f"{action!r} is not in the permissions table "
                         f"(known: {', '.join(ACTIONS)})")
    value = str(value or "").strip().lower()
    if value not in VALUES:
        raise WriteError(f"agent must be one of {', '.join(VALUES)} (got {value!r})")

    def mutate(doc: dict) -> None:
        block = doc.get("permissions")
        if block is None:
            block = doc["permissions"] = {}
        if not isinstance(block, dict):
            raise WriteError("the config's permissions block is not a mapping; "
                             "fix it in ~/.claude-launcher/.claunch.yaml first")
        row = block.get(action)
        row = dict(row) if isinstance(row, dict) else {}
        row[AXIS] = value
        block[action] = row

    return store.update(mutate)


def problems(doc: Optional[dict] = None) -> List[str]:
    """Every typo in the ``permissions`` block, as ``key: what`` lines.

    Read by the tests and usable by a validate command; :func:`allows` does
    not consult it, because a bad value must already read as deny there.
    """
    block = _block(doc)
    errs: List[str] = []
    for key, row in block.items():
        if key not in ACTIONS:
            errs.append(
                f"permissions.{key}: unknown action (known: "
                f"{', '.join(ACTIONS)})")
            continue
        if not isinstance(row, dict):
            errs.append(f"permissions.{key}: must be a mapping, e.g. "
                        f"{{agent: deny}}")
            continue
        for axis, value in row.items():
            if axis != AXIS:
                errs.append(
                    f"permissions.{key}.{axis}: only the {AXIS} axis is "
                    f"governed (a person is always allowed)")
                continue
            if not isinstance(value, str) or value.strip().lower() not in VALUES:
                errs.append(
                    f"permissions.{key}.{axis}: one of "
                    f"{', '.join(VALUES)} (got {value!r})")
    return errs
