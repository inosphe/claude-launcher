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

Only the ``agent`` axis is governed. A person — a request with no actor
header, or the dashboard's cookie — is always allowed: this table asks what
an *agent* may do on its own, and a person's click is the thing an agent's
request is escalated to. That is why the three defaults are ``deny`` and
``spec.plan`` alone is ``allow``: a dry run writes nothing, so an agent may
prepare the work it will ask a person to import.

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


def _entry(block: dict, action: str) -> Optional[str]:
    """The ``agent`` value the block gives ``action``, or None when it does
    not name it (or gives something that is not ``allow``/``deny``)."""
    row = block.get(action)
    if not isinstance(row, dict):
        return None
    value = row.get(AXIS)
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if value in VALUES else None


def table(doc: Optional[dict] = None) -> Dict[str, str]:
    """Every action mapped to the value in force: the config's own value
    where it has a usable one, else :data:`DEFAULTS`, else :data:`UNLISTED`
    for an action this module does not know (reported by :func:`problems`)."""
    block = _block(doc)
    out: Dict[str, str] = {}
    for action in ACTIONS:
        out[action] = _entry(block, action) or DEFAULTS[action]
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
    if value is None:
        if action in ACTIONS:
            value = DEFAULTS[action]
        else:
            return False, (
                f"{action!r} is not in the permissions table; an action the "
                f"table does not name is denied to an agent (permissions."
                f"{action}: {{agent: allow}} to open it)"
            )
    if value == "allow":
        return True, ""
    return False, (
        f"{action} is a person's action and permissions.{action}.agent is "
        f"deny — this is refused to an agent. Ask the user to do it, or set "
        f"'permissions.{action}: {{agent: allow}}' in "
        "~/.claude-launcher/.claunch.yaml"
    )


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
