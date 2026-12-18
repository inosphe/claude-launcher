"""Agent-initiated session spawning: what a session may create, and how much.

An agent running inside a managed session can ask the daemon for a **child
session** — another harness, in its own PTY, that the parent then briefs and
talks to over a mesh. That is a genuinely new kind of caller: every other way a
session comes into being has a human behind it, typing ``claunch new-session``
or clicking the dashboard.

So the request is deliberately *not* the full :class:`SessionDef`. A child
**inherits** its parent's harness, profile, cwd, args and env, and the agent
supplies only the things that make the child a different worker — a name, a
mesh handle and role, an opening task. Everything else has to be unlocked, per
field, in ``~/.claude-launcher/.claunch.yaml``::

    spawn:
      enabled: true
      max_depth: 3             # root session = depth 0 -- hard
      allow_profile: false
      allow_cwd: false
      allow_workspace: true    # ...the one field that starts open
      allow_args: false
      allow_env: false

``cwd`` and ``workspace`` both set the child's working directory, and they are
unlocked separately because they are not the same risk. ``cwd`` is a free-text
path, which is the easiest thing in a spawn request to get wrong — a typo, a
stale path, the wrong drive — and it fails late, as a PTY that could not start.
``workspace`` names a directory the user registered once with ``claunch
workspace add``, so it is a pick from a list rather than a spelling, and an
unknown name is refused *with the known ones* instead of spawning something
nobody vouched for.

That difference is why ``allow_workspace`` is the **one unlock that defaults
to true**: every other field lets an agent invent a value, while this one only
lets it choose from a list the user already vouched for, and an empty registry
means it can choose nothing at all. It is the web UI's directory picker handed
to an agent, which has neither a filesystem in front of it nor a shell that
completes paths. What it does widen is reach — a child can be sent into
another registered repository and will edit the files there — so a fleet that
registered its workspaces for the *browser* and does not want agents moving
between them turns this one off.

**This is a surface, not a sandbox.** An agent holds the daemon's API token
(it reads the same token file the CLI does), so nothing here stops a
determined agent from calling ``POST /api/sessions`` directly and building
whatever it likes. What the policy buys is the same thing cflow's missing
``approve`` tool buys: the *offered* action is the safe one, so an agent
following its tools cannot wander into spawning a session under another
profile, in another directory, with flags nobody chose. Treat the numbers as
blast-radius limits on honest mistakes — runaway recursion, a fan-out loop —
not as a security boundary against a hostile session.

There is no cap on how many children a session has: a fifth child someone
actually wanted is never refused, warned about or counted against a slot.
``max_depth`` is the one count limit and stays hard: runaway recursion is the
mistake the limits are for, depth is the axis it runs away on, and there the
cheap-when-wrong direction is the refusal. A ``spawn.max_children`` key left in
an older ``.claunch.yaml`` is read as an unknown key and ignored.
"""

from __future__ import annotations

import subprocess
import time
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from . import (
    auto_compact as auto_compact_mod,
    dsh_provider,
    harness_policy,
    harnesses,
    lineage,
    profile as profile_mod,
    projects,
    provider_spec,
    providers,
    store,
    transcripts,
    workspaces,
    worktree as worktree_mod,
)
from .reposync import DEFAULT_BRANCHES as TRUNK_BRANCHES

#: Policy defaults. Permissive enough that spawning works out of the box,
#: restrictive enough that a child is always recognisably a copy of its
#: parent: the fields that decide *what runs* stay inherited until the user
#: says otherwise.
DEFAULTS = {
    "enabled": True,
    "max_depth": 3,
    "allow_profile": False,
    "allow_cwd": False,
    # The exception to "inherited until the user says otherwise": a workspace
    # is a pick from a list the user vouched for, not a value an agent
    # invents, so an unregistered directory stays unreachable either way.
    "allow_workspace": True,
    # Same exception, same reason: a worktree is not a directory an agent
    # invented, it is a second checkout of the repository the parent is
    # already standing in -- derived from what the child would have inherited
    # anyway, and the one way a child gets a checkout it cannot collide in.
    "allow_worktree": True,
    "allow_args": False,
    "allow_env": False,
}

#: The per-field unlocks, mapped to the request key they govern. Kept as data
#: so the error message, the capability report and the check itself cannot
#: drift apart.
_GATED_FIELDS = (
    ("profile", "allow_profile"),
    # The same gate as profile because it is the same question — whose login
    # does the child hold. A borrow keeps the inherited config dir and swaps
    # only the auth, which is not a smaller grant than swapping the profile.
    ("borrow", "allow_profile"),
    ("cwd", "allow_cwd"),
    ("workspace", "allow_workspace"),
    ("args", "allow_args"),
    # A model becomes a harness argv flag at launch, so the same policy that
    # permits arbitrary args governs this closed, named override too.
    ("model", "allow_args"),
    # Reasoning effort is emitted as a harness argv/config argument alongside
    # the model, so it has the same override policy and inheritance rules.
    ("effort", "allow_args"),
    # A session's builtin-tool choice reaches the harness as launch
    # arguments/env, like the two above.
    ("tools", "allow_args"),
    # A session's MCP server selection reaches the harness as launch
    # arguments (--mcp-config/--strict-mcp-config), like the three above.
    ("mcp_servers", "allow_args"),
    ("env", "allow_env"),
    # Last on purpose: it is cut from whatever directory the fields above
    # settled on, so a worktree of a workspace is a worktree of that
    # workspace and not of the parent's own checkout.
    ("worktree", "allow_worktree"),
)

#: The gated fields a person's fleet launch may set on a child regardless of
#: the policy (:func:`check`'s ``person_fields``).
PERSON_FIELDS = ("profile", "model", "effort")

#: What ``worktree: auto`` becomes between :func:`check` and
#: :func:`make_worktree`. "A checkout of its own, you name it" is a question
#: neither of them can answer alone: the name is ``<parent>-<child>-<stamp>``
#: and the child has no name until the manager stages it, so the request
#: travels as this sentinel and is resolved where both halves are known. It
#: is not a legal worktree name (``validate_name`` refuses ``@``), which is
#: why it cannot collide with one a caller typed.
AUTO_WORKTREE = "@auto"

#: Refusals for keys that do not name a field of the child's definition.
#: ``workspace`` resolves to ``cwd``, so the generic "inherits its parent's
#: workspace" would name something the child does not have.
_DENIALS = {
    "borrow": (
        "a spawned session authenticates the way its parent does — set "
        "'spawn.allow_profile: true' in ~/.claude-launcher/.claunch.yaml to let an agent "
        "choose whose login a child runs under (profile and borrow alike)"
    ),
    "workspace": (
        "a spawned session inherits its parent's working directory — set "
        "'spawn.allow_workspace: true' in ~/.claude-launcher/.claunch.yaml to let an agent "
        "move a child to a directory you registered with 'claunch workspace add'"
    ),
    "worktree": (
        "a spawned session inherits its parent's working directory, and may "
        "not cut a checkout of its own — set 'spawn.allow_worktree: true' in "
        "~/.claude-launcher/.claunch.yaml to let a child have a git worktree of the repository "
        "its parent is in"
    ),
}


class SpawnDenied(Exception):
    """Raised when a spawn request exceeds what the policy allows.

    Distinct from :class:`~claude_launcher.daemon.harness.HarnessError`: that
    one means the definition is unbuildable, this one means it was buildable
    and refused. The API maps it to 403, so an agent can tell "I asked for
    something I am not allowed" from "I asked for something impossible".
    """


@dataclass(frozen=True)
class SpawnPolicy:
    enabled: bool = True
    max_depth: int = 3
    allow_profile: bool = False
    allow_cwd: bool = False
    allow_workspace: bool = True
    allow_worktree: bool = True
    allow_args: bool = False
    allow_env: bool = False

    @classmethod
    def load(cls, doc: Optional[dict] = None) -> "SpawnPolicy":
        """Read the ``spawn`` block, falling back to :data:`DEFAULTS`.

        A malformed block is read as the defaults rather than raising: the
        policy is consulted on a path an agent triggers, and a YAML typo that
        made every spawn fail with a parse error would be diagnosed as a
        broken feature, not a broken config.
        """
        raw = (doc if doc is not None else store.load()).get("spawn")
        block = dict(DEFAULTS)
        if isinstance(raw, dict):
            block.update({k: v for k, v in raw.items() if k in DEFAULTS})
        return cls(
            enabled=bool(block["enabled"]),
            max_depth=max(0, _int(block["max_depth"], DEFAULTS["max_depth"])),
            allow_profile=bool(block["allow_profile"]),
            allow_cwd=bool(block["allow_cwd"]),
            allow_workspace=bool(block["allow_workspace"]),
            allow_worktree=bool(block["allow_worktree"]),
            allow_args=bool(block["allow_args"]),
            allow_env=bool(block["allow_env"]),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "max_depth": self.max_depth,
            "allow_profile": self.allow_profile,
            "allow_cwd": self.allow_cwd,
            "allow_workspace": self.allow_workspace,
            "allow_worktree": self.allow_worktree,
            "allow_args": self.allow_args,
            "allow_env": self.allow_env,
        }


def _int(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def resolve_workspace(token: str) -> str:
    """The directory a workspace name (or path) stands for.

    Resolving *here* rather than letting the path travel to the PTY is the
    whole point of the registry: an unknown name is answered with the known
    ones, in a refusal the agent can act on, instead of surfacing three layers
    down as a harness that could not start in a directory nobody vouched for.
    """
    found = workspaces.find(token)
    if found is None:
        known = ", ".join(w.name for w in workspaces.list_all())
        raise SpawnDenied(
            f"no workspace named {token!r} — registered: "
            f"{known or '(none)'}. Registering one is the user's call: "
            "'claunch workspace add DIR'"
        )
    if not found.exists():
        # A workspace on a removable drive is legitimately absent half the
        # time, so this is a state, not a broken registry — say which it is.
        raise SpawnDenied(
            f"workspace {found.name!r} points at {found.path}, which is not "
            "there right now — a child cannot start in it"
        )
    return found.path


#: The refusal for a request naming both directory keys, shared with the
#: daemon's create check (``POST /api/sessions/check``) so the two answer alike.
BOTH_DIRS = (
    "give 'workspace' or 'cwd', not both — they set the same thing, "
    "and which one won would be a coin toss"
)


def _notify_parent(request) -> bool:
    """Spawn's ``notify_parent``: ``off``/false/0 -> False, ``on``/true/1 ->
    True; anything else is refused (claunch-0d6c2)."""
    value = request.get("notify_parent")
    if isinstance(value, str):
        value = value.strip().lower()
    if value in ("off", "false", "0", 0, False):
        return False
    if value in ("on", "true", "1", 1, True):
        return True
    raise ValueError("notify_parent must be on or off")


def check(
    policy: SpawnPolicy,
    request: dict,
    *,
    parent: dict,
    depth: int,
    warnings: Optional[List[str]] = None,
    exempt_depth: bool = False,
    person_fields: bool = False,
) -> dict:
    """Validate a spawn request and return the child's inherited overrides.

    ``parent`` is the parent session's definition (``SessionDef.to_dict()``),
    ``depth`` its own depth in the session tree. The return value is the subset of a
    :class:`SessionDef` the child should be built from — inherited values,
    with any *permitted* override applied.

    ``warnings`` is a list this appends to: a request that is *allowed* but
    worth saying something about leaves its sentence there. An out-parameter
    rather than a second return value because a caller that does not care --
    every test that only asks "was this permitted" -- should not have to
    unpack a tuple to find out. Passing nothing discards the warnings; it
    never changes the verdict.

    ``exempt_depth`` lifts the *count* limit ``max_depth`` for this one request. It is a keyword the daemon's own
    code passes, never a field of the request: the request dict is what an
    agent or a form sent, and a key in it named ``exempt_depth`` is ignored
    here exactly like any other unknown key, so no client can talk its way
    past the tree limits. The one caller today is the PR wizard's monitor
    child (``daemon/api.h_session_pr``): a session that only watches a pull
    request and reports back is not the runaway nesting the depth limit
    exists to stop, and refusing it would leave a worker at the bottom of
    its tree unable to have its own PR watched. ``enabled: false`` still
    refuses -- the exemption is about counts, not about whether spawning is
    on at all.

    ``person_fields`` lifts the gates of :data:`PERSON_FIELDS` (whose login
    and which model) for this one request. Like ``exempt_depth`` it is the
    daemon's own keyword, never a request field: the one caller is the
    dashboard's fleet launch (``daemon/fleet_api``), which a person runs and
    in which that person picked each member's profile by hand. The gates
    exist so an *agent* cannot choose whose credentials a child holds; a
    person who can start a top-level session on any profile is not that
    case. Every other gate (cwd, args, env, ...) still applies.

    Raises :class:`SpawnDenied` with a message written for the agent that will
    read it: what was refused, and which config key would allow it.
    """
    if not policy.enabled:
        raise SpawnDenied(
            "spawning is switched off on this daemon "
            "(set 'spawn.enabled: true' in ~/.claude-launcher/.claunch.yaml)"
        )
    if depth >= policy.max_depth and not exempt_depth:
        raise SpawnDenied(
            f"this session is already {depth} level(s) deep and the limit is "
            f"{policy.max_depth} (spawn.max_depth) — give the work to an "
            "existing session instead of nesting further"
        )

    child = {
        "harness": parent.get("harness") or "",
        "profile": parent.get("profile") or None,
        "cwd": parent.get("cwd") or "",
        "args": list(parent.get("args") or ()),
        "model": parent.get("model") or None,
        "effort": parent.get("effort") or None,
        "env": dict(parent.get("env") or {}),
        # Auth travels with the profile: a child of a session that borrows
        # (or runs tokenless) authenticates the way its parent does, or it
        # would not be recognisably a copy of it.
        "borrow": parent.get("borrow") or None,
        "null_token": bool(parent.get("null_token")),
    }
    if parent.get("tools") is not None:
        child["tools"] = list(parent.get("tools") or [])
    if parent.get("mcp_servers") is not None:
        child["mcp_servers"] = list(parent.get("mcp_servers") or [])

    if request.get("harness"):
        raise SpawnDenied(
            "a child's harness is read-only and comes from its profile; "
            "choose an allowed profile instead of sending 'harness'"
        )

    if request.get("workspace") and request.get("cwd"):
        raise SpawnDenied(BOTH_DIRS)

    if request.get("null_token"):
        # Ungated on purpose: --null takes a credential away rather than
        # granting one — the child boots logged out. It replaces the auth the
        # child would have inherited, a parent's borrow included; asked for
        # *alongside* a borrow of its own, the definition is refused
        # downstream, exactly as `run` refuses the pair.
        child["null_token"] = True
        child["borrow"] = None

    for key, gate in _GATED_FIELDS:
        value = request.get(key)
        # An empty model or effort explicitly returns a child to the harness
        # default. It must remain distinguishable from an omitted value,
        # which inherits the parent's selection.
        if key in ("model", "effort"):
            if key not in request or value is None:
                continue
        elif key in ("tools", "mcp_servers"):
            # An explicit empty list is "no tools" / "no MCP servers"; only
            # an absent key inherits the parent's choice.
            if key not in request or value is None:
                continue
        elif key == "worktree":
            # Reserved words (claunch-ouvjx): only an absent key or null
            # inherits. "", a boolean and "true"/"false" are refused here,
            # before the gate, so the caller learns the right spelling
            # whatever the policy says; "none" is the explicit "no checkout
            # of its own", which asks the policy for nothing. A refusal is a
            # WorktreeError (400, an impossible request), not SpawnDenied
            # (403, a request the policy does not allow).
            if value is None:
                continue
            value = worktree_mod.spawn_choice(value)
            if value == worktree_mod.SPAWN_NONE:
                continue
        elif value in (None, "", [], {}) or value is False:
            continue
        if not getattr(policy, gate) and not (person_fields and key in PERSON_FIELDS):
            raise SpawnDenied(
                _DENIALS.get(key)
                or (
                    f"a spawned session inherits its parent's {key} — set "
                    f"'spawn.{gate}: true' in ~/.claude-launcher/.claunch.yaml to let an agent "
                    f"choose it"
                )
            )
        if key == "args":
            child["args"] = [str(a) for a in value]
        elif key in ("model", "effort"):
            child[key] = str(value).strip() or None
        elif key in ("tools", "mcp_servers"):
            # The same spelling the CLI takes: a list, or "a,b" / "none".
            if isinstance(value, str):
                text = value.strip()
                chosen = (
                    [] if text.lower() in ("", "none", "off")
                    else [p.strip() for p in text.split(",") if p.strip()]
                )
            else:
                chosen = [str(v) for v in value]
            child[key] = chosen
        elif key == "borrow":
            child["borrow"] = str(value)
            # An explicit borrow replaces inherited tokenlessness — unless
            # this same request also said null, which is refused downstream
            # rather than resolved by whichever key happened to win here.
            if not request.get("null_token"):
                child["null_token"] = False
        elif key == "env":
            child["env"] = {**child["env"], **{str(k): str(v) for k, v in value.items()}}
        elif key == "workspace":
            child["cwd"] = resolve_workspace(str(value))
        elif key == "worktree":
            # Recorded, not cut. `check` decides what a child may be; making
            # a directory is not deciding, and a request that is refused
            # further down must not leave a checkout on disk behind it. See
            # `make_worktree`, which the manager calls once staging is sure.
            #
            # `auto` is "one of its own, you name it" -- the only answer
            # available to a caller that cannot name the checkout because it
            # does not yet know which session will get it. `value` was read
            # by `worktree.spawn_choice` above, so it is `auto` or a name.
            child["worktree"] = (
                AUTO_WORKTREE if value == worktree_mod.SPAWN_AUTO else value
            )
        else:
            child[key] = str(value)

    # ``:HARNESS`` keeps the parent's profile and changes only the harness
    # (claunch-gqgcz): a caller that knows which program it wants need not
    # know which profile it runs on. (improv-worker-v2's reviewer_harness input
    # used it; its reviewer_route now always names a profile, claunch-cvife.1.)
    # It rode the allow_profile gate above like any other selector.
    requested = str(request.get("profile") or "").strip()
    if requested.startswith(":"):
        inherited = str(parent.get("profile") or "").strip()
        if not inherited:
            raise SpawnDenied(
                f"profile {requested!r} keeps the parent's profile, and this "
                "session runs without one; name it as PROFILE:HARNESS"
            )
        child["profile"] = (
            f"{profile_mod.split_selector(inherited)[0]}{requested}"
        )

    # A profile override can legitimately change the harness; that is now the
    # only route. Re-resolve it before fork validation and discard inherited
    # command/auth fields that belonged to the parent's different program.
    if child.get("profile"):
        selected = lineage.effective_harness(
            profile_mod.require_selector(str(child["profile"]))
        )
        if selected != child.get("harness"):
            child["harness"] = selected
            if not request.get("args"):
                child["args"] = []
            if "model" not in request:
                child["model"] = None
            if "effort" not in request:
                child["effort"] = None
            if "tools" not in request:
                child.pop("tools", None)
            if "mcp_servers" not in request:
                child.pop("mcp_servers", None)
            if not request.get("borrow"):
                child["borrow"] = None
            if not request.get("null_token"):
                child["null_token"] = False

    if request.get("auto_compact") is not None:
        # Ungated on purpose, like null_token: when the child's conversation
        # compacts grants it no credential, tool or argv of its own — it is
        # two named keys of claude's env (see claude_launcher.auto_compact),
        # applied over the env the child inherited. After the profile
        # re-resolution above, because only a claude child reads them.
        enabled, window = auto_compact_mod.parse(request["auto_compact"])
        if child.get("harness") != harnesses.CLAUDE_HARNESS:
            raise ValueError(
                "auto_compact is claude's switch; this child runs "
                f"{child.get('harness')!r}"
            )
        child["env"] = auto_compact_mod.with_auto_compact(
            child["env"], enabled=enabled, window=window
        )
        # The compaction range (claunch-iod34) rides the same body: given, it
        # is the child's own range, and its max wins over ``window`` at spawn.
        from . import compact_range

        has_range, rng = compact_range.from_request(request["auto_compact"])
        if has_range:
            child["env"] = compact_range.with_range(child["env"], rng)
            if rng is not None and window and warnings is not None:
                warnings.append(
                    f"auto_compact.window {window} ignored: the compaction "
                    f"range {rng[0]},{rng[1]} compacts at its max ({rng[1]})"
                )

    if request.get("tool_search") is not None:
        # Ungated like auto_compact: one named key of the child's env (see
        # claude_launcher.mcp_surface) that picks its MCP tool surface and
        # grants it no credential, tool or argv. Applied over the env the
        # child inherited from the parent.
        from . import mcp_surface

        normalized = mcp_surface.normalize_tool_search(request["tool_search"])
        if child.get("harness") != harnesses.CLAUDE_HARNESS:
            raise ValueError(
                "tool_search is claude's switch; this child runs "
                f"{child.get('harness')!r}"
            )
        child["env"] = mcp_surface.with_tool_search(child["env"], value=normalized)

    if request.get("mcp_surface") is not None:
        # Ungated like tool_search: one named env key (CLAUNCH_MCP_SURFACE)
        # explicitly choosing legacy or eco for the child's MCP connection.
        from . import mcp_surface

        normalized = mcp_surface.normalize_surface(request["mcp_surface"])
        if child.get("harness") != harnesses.CLAUDE_HARNESS:
            raise ValueError(
                "mcp_surface is claude's switch; this child runs "
                f"{child.get('harness')!r}"
            )
        child["env"] = mcp_surface.with_surface(child["env"], value=normalized)

    if request.get("auto_key_switch") is not None:
        # Ungated on purpose, like auto_compact and --null above: it hands the
        # child no credential it would not already have had. The pool belongs
        # to the profile the child inherits (or one the allow_profile gate
        # already let the caller name); this only says that when the key it
        # launched on hits a usage limit the daemon may restart it on another
        # usable key of that same pool and type ``continue``. It is the
        # operator's answer about what happens to the child's own faults, and
        # a child that had it while its siblings did not is not a wider grant.
        # Read as on/off like window_keepwarm below: bool("false") is True, so
        # a string from an HTTP body or a form would have turned it on
        # (claunch-2qrdr).
        from .daemon.keepwarm import parse_flag

        switch = parse_flag(request.get("auto_key_switch"))
        if switch is None:
            raise ValueError(
                "auto_key_switch must be on/off (true/false), not "
                f"{request.get('auto_key_switch')!r}"
            )
        child["auto_key_switch"] = switch

    if request.get("window_keepwarm") is not None:
        # Ungated like auto_key_switch: it only says whether the daemon types
        # a keep-warm ping into this child while it waits for the measurement
        # window (claunch-uz50d). Unset leaves the template/profile default.
        # Read like the session route does: bool("false") is True, so a
        # string "off" from a form or a CLI would have turned it on.
        from .daemon.keepwarm import parse_flag

        flag = parse_flag(request.get("window_keepwarm"))
        if flag is None:
            raise ValueError(
                "window_keepwarm must be on/off (true/false), not "
                f"{request.get('window_keepwarm')!r}"
            )
        child["window_keepwarm"] = flag

    if request.get("notify_parent") is not None:
        # claunch-0d6c2: 'off' (or false) turns the default parent notices
        # for this child off. Ungated like auto_key_switch: it grants nothing.
        child["notify_parent"] = _notify_parent(request)

    if "model" in request:
        # After the profile re-resolution: a preset names a slot in the
        # CHILD's profile, which is only known now (claunch-yl0to).
        _resolve_model_preset(child)

    _file_under_project(policy, child, request, parent=parent, warnings=warnings)

    if request.get("fork"):
        _fork_parents_conversation(child, parent, request)
        _inherit_fork_settings_snapshot(child, parent)

    return child


#: The Claude alias that reaches each model role through the profile's
#: environment (``--model=haiku`` reads ``ANTHROPIC_DEFAULT_HAIKU_MODEL``).
#: Read off the two tables rather than typed: a role whose variables carry no
#: alias (``subagent``) has none here and resolves to its declared id.
_CLAUDE_ROLE_ALIASES: Dict[str, str] = {
    role: alias
    for role, variables in provider_spec.CLAUDE_MODEL_VARS.items()
    for alias, var in provider_spec.CLAUDE_ALIAS_VARS.items()
    if var in variables
}


def _resolve_model_preset(child: dict) -> None:
    """Turn a model preset (``small``, ``large``...) into the child's model.

    A preset is one of :data:`provider_spec.MODEL_ROLES` and names a slot in
    the child's profile, not a model: a workflow can ask for "the small
    model" without knowing which backend the profile it delegates to talks
    to. How the slot reaches the backend differs by harness:

    * claude: ``default`` is the harness default (no ``--model``: the profile
      already pins ``ANTHROPIC_MODEL``); ``small``/``medium``/``large``/
      ``xlarge`` are the aliases Claude Code resolves through the profile's
      environment (``haiku``/``sonnet``/``opus``/``fable``), so a profile
      that declares no models
      still gets Claude's own tiers; a role without an alias (``subagent``)
      is the id the profile declares for it, falling back like the env does.
    * every other harness (codex): the id the profile declares for the role
      (``medium`` with only ``default`` declared reads ``default``'s id, and
      the other way round -- :data:`provider_spec.ROLE_FALLBACKS`).
      Codex never reads ``spec.models`` (translators.codex), so an undeclared
      slot has no answer, and passing the word through would launch
      ``-c model=small``. That is refused, naming the profile — except
      ``default``, which is the harness's own default and is reached by
      passing no model at all (claunch-61vj3).

    A child that borrows reads the slot from the **lender**: the launch runs
    on that profile's backend, so its ``models:`` table is the one that names
    the id. Claude's aliases stay aliases either way — the env resolves them,
    and on a borrow it is the lender's env.

    Any other value is a model name the harness takes as it is.
    """
    role = str(child.get("model") or "").strip()
    if role not in provider_spec.MODEL_ROLES:
        return
    claude = child.get("harness") == harnesses.CLAUDE_HARNESS
    if claude and role == "default":
        child["model"] = None
        return
    if claude and role in _CLAUDE_ROLE_ALIASES:
        child["model"] = _CLAUDE_ROLE_ALIASES[role]
        return
    entry = harnesses.get(str(child.get("harness") or ""))
    is_dsh = entry is not None and entry.provider_adapter == dsh_provider.ADAPTER
    selector = str(child.get("profile") or "").strip()
    declared = None
    if selector:
        try:
            spec = providers.launch_spec(
                profile_mod.require_selector(selector),
                borrow=(
                    profile_mod.require(child["borrow"])
                    if child.get("borrow")
                    else None
                ),
            )
            declared = spec.model(role)
        except (
            profile_mod.ProfileError,
            providers.ProviderError,
        ) as exc:
            raise SpawnDenied(
                f"model preset {role!r} could not be read from profile "
                f"{selector!r}: {exc}"
            ) from None
    if is_dsh:
        # dsh saves the provider table's role word (d-model), not a backend
        # id: the overlay projection and the ACP config option resolve it at
        # launch.  The role still needs a model in the provider table so a
        # typo or an undeclared role is refused here rather than at launch;
        # ``default`` may fall back to the table's first model.
        if declared or role == "default":
            child["model"] = role
            return
        where = f"profile {selector!r}" if selector else "this session's provider"
        raise SpawnDenied(
            f"model preset {role!r} has no model in {where} for the "
            f"{child.get('harness')!r} harness: declare it as models.{role} of the "
            "profile's provider, or name the model itself"
        )
    if declared:
        child["model"] = declared
        return
    if claude:
        # subagent with no declared id: the env's own fallback is small
        child["model"] = _CLAUDE_ROLE_ALIASES.get(provider_spec.ROLE_FALLBACKS.get(role, ""))
        return
    if role == "default":
        # No id to ask the harness for: its own default is what a launch
        # with no model argument runs (claunch-61vj3).
        child["model"] = None
        return
    where = f"profile {selector!r}" if selector else "this session's provider"
    raise SpawnDenied(
        f"model preset {role!r} has no model in {where} for the "
        f"{child.get('harness')!r} harness: declare it as models.{role} of the "
        "profile's provider, or name the model itself"
    )


def _same_profile(child: dict, parent: dict) -> bool:
    """Whether the child keeps the parent's profile name (harness aside)."""
    def name(d: dict) -> str:
        value = str(d.get("profile") or "").strip()
        return value.split(":", 1)[0] if value else ""

    return name(child) == name(parent)


def carry_forked_conversation(child: dict, request: dict, *, parent: dict) -> None:
    """Copy the parent's conversation into the child's profile for a fork.

    A fork reopens the parent's transcript, and a harness looks for it under
    the CHILD's config dir: claude in ``projects/<cwd>/<id>.jsonl``, codex in
    ``<CODEX_HOME>/sessions/**``. With the same profile that is the parent's
    own file. With another one (claunch-yl0to: a cheaper profile for an easy
    task) nothing is there, so the copy is put there -- a copy, never a move:
    the parent's conversation is untouched, as a fork promises.

    Called once nothing can refuse the request any more (beside
    :func:`make_worktree`), so a refused spawn leaves no file behind and the
    copy is as fresh as the moment the child launches.
    """
    if not request.get("fork"):
        return
    parent_sel = str(parent.get("profile") or "").strip()
    child_sel = str(child.get("profile") or "").strip()
    if not parent_sel or not child_sel:
        return
    try:
        src_prof = profile_mod.require_selector(parent_sel)
        dst_prof = profile_mod.require_selector(child_sel)
    except profile_mod.ProfileError as exc:
        raise SpawnDenied(f"cannot copy the conversation for the fork: {exc}") from None
    if src_prof.config_dir == dst_prof.config_dir:
        return
    import shutil

    conversation = str(parent.get("conversation_id") or "")
    if child.get("harness") == "codex":
        from .daemon import codex_sessions

        entry = harnesses.get("codex")
        src_home = entry.profile_home(src_prof.config_dir)
        src = codex_sessions.find(src_home, conversation)
        if src is None:
            raise SpawnDenied(f"the parent's Codex conversation {conversation} is not on disk")
        dst = entry.profile_home(dst_prof.config_dir) / Path(src).relative_to(src_home)
    else:
        src = transcripts.find(src_prof.config_dir, conversation)
        if src is None:
            raise SpawnDenied(f"the parent's conversation {conversation} is not on disk")
        dst = transcripts.project_dir(dst_prof.config_dir, str(child.get("cwd") or "")) / Path(src).name
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _file_under_project(
    policy: SpawnPolicy,
    child: dict,
    request: dict,
    *,
    parent: dict,
    warnings: Optional[List[str]],
) -> None:
    """Settle the child's project, and the directory that follows from it.

    A child is filed under its parent's project unless the request names
    another — ungated, because a project is a label on the roster and not a
    change to what runs. What *is* gated is the one consequence a project
    has at spawn time: when the request names a project and nothing about
    where the child should sit (no ``cwd``, ``workspace`` or ``worktree``),
    the child starts in that project's default workspace. That is a move to
    a registered directory, exactly what ``allow_workspace`` governs, so it
    takes the same gate — and when the gate is shut the child simply stays
    in its parent's directory, with a warning rather than a refusal, because
    a default that was not asked for by name is not something to fail on.
    """
    asked = str(request.get("project") or "").strip()
    inherited = str(parent.get("project") or "").strip()
    chosen = projects.normalize(asked or inherited)
    if asked:
        try:
            projects.require(asked)
        except projects.ProjectError as exc:
            raise SpawnDenied(str(exc)) from None
    # Written only when it says something: a child of the default project
    # carries no key, the same rule the session record itself keeps.
    if chosen != projects.DEFAULT:
        child["project"] = chosen
    if not asked or any(request.get(k) for k in _MOVES_THE_CHILD):
        return
    default_cwd = projects.default_cwd(chosen)
    if not default_cwd:
        return
    if not policy.allow_workspace:
        if warnings is not None:
            warnings.append(
                f"project {chosen!r} has a default workspace, but "
                "spawn.allow_workspace is off — the child stays in its "
                "parent's directory"
            )
        return
    child["cwd"] = resolve_workspace(default_cwd)


#: The request keys that send a child somewhere other than its parent's
#: directory. They are what makes a fork impossible, so they are listed once,
#: here, rather than spelled again in the refusal.
_MOVES_THE_CHILD = ("cwd", "workspace", "worktree")


def can_fork(parent: Optional[dict]) -> bool:
    """Whether ``parent`` has a conversation a child could be handed a copy of.

    The same facts :func:`_fork_parents_conversation` refuses on, asked ahead
    of time — it is what the capability report and the spawn wizard's Fork row
    both need, and asking it in one place is what keeps the offer and the
    refusal from disagreeing.

    A pinned id is not yet a conversation: claude writes the jsonl on the
    session's first turn, and a parent spawned seconds ago has an id and no
    transcript (measured window 7-28 s — see
    :func:`claude_launcher.daemon.harness.restores_blank`). ``--resume`` of a
    file claude never wrote is fatal on startup, so offering the fork there
    hands the operator a child that exits instead of one that inherits.
    :func:`_on_disk` is what asks, and a file with nothing in it counts as
    never written (:func:`claude_launcher.transcripts._has_content`): the
    same window can be caught one step later, with the file created and
    the first turn not yet in it.
    """
    if not parent:
        return False
    return (
        harnesses.supports_conversation_fork(parent.get("harness"))
        and bool(parent.get("conversation_id"))
        and _on_disk(parent)
    )


def _on_disk(parent: dict) -> bool:
    """Whether the parent's pinned conversation has a transcript behind it.

    Generous in exactly one direction, and deliberately. When the profile
    cannot be resolved (an unknown selector, an unreadable config) this
    answers *yes* rather than no: a wrong yes costs one child that fails
    loudly at startup with claude's own "No conversation found with session
    ID", while a wrong no takes the fork off the form with a reason that is
    not true and no way for the operator to tell. The unprovable case is the
    one where the loud failure is the better of the two.

    That trade is also why the question stops where it does. A transcript
    that is on disk but cannot be read — corrupt, permission-denied, held
    by another process — is answered *yes* here and dies in the child.
    Widening the check to readability would answer *no* to files this
    process merely cannot open at this instant, which is the expensive
    error above (claunch-vxca, ruled 2026-09-21: take the size, leave
    readability). An empty file is the one case with no such doubt, and
    :func:`claude_launcher.transcripts.exists` excludes it.
    """
    conversation = str(parent.get("conversation_id") or "")
    if not conversation:
        return False
    selector = str(parent.get("profile") or "")
    if not selector:
        return True
    try:
        prof = profile_mod.require_selector(selector)
    except Exception:  # noqa: BLE001 — ProfileError and anything under it
        return True
    if parent.get("harness") == "codex":
        from .daemon import codex_sessions

        entry = harnesses.get("codex")
        return bool(entry and codex_sessions.find(
            entry.profile_home(prof.config_dir), conversation
        ))
    return transcripts.exists(
        prof.config_dir, conversation, str(parent.get("cwd") or "")
    )


def _inherit_fork_settings_snapshot(child: dict, parent: dict) -> None:
    """A forked conversation on the same backend keeps the parent's settings.

    A quick-fork copies the parent's conversation (and the tool calls that
    depend on its MCP surface), so on the same profile, harness and borrow it
    must launch with the settings env the parent froze on its first launch
    even when template or profile env changed since. A profile- or
    borrow-changing fork must not pair the new profile's fresh auth with the
    old snapshot's endpoint/model settings, so it takes no snapshot and
    captures its own on first launch. A parent without a snapshot
    (pre-upgrade, or not yet captured) also leaves the child to capture the
    live settings on its own first launch; auth and runtime keys are not part
    of the snapshot.
    """
    if str(child.get("harness") or "") != str(parent.get("harness") or ""):
        return
    if not _same_profile(child, parent):
        return
    if str(child.get("borrow") or "") != str(parent.get("borrow") or ""):
        return
    snapshot = parent.get("settings_snapshot")
    if isinstance(snapshot, dict):
        child["settings_snapshot"] = deepcopy(snapshot)


def _fork_parents_conversation(child: dict, parent: dict, request: dict) -> None:
    """Point the child at a COPY of the parent's own conversation.

    ``fork`` uses Claude's ``--resume <id> --fork-session`` or Codex's
    ``fork <id>``: the child opens the parent's conversation, copied, so it
    starts knowing everything the parent knew and diverges from its first
    word. The parent's own conversation is untouched.

    **Ungated on purpose**, and for the same reason as ``null_token``: it
    grants the child nothing its parent did not already hold. The thing being
    copied *is* the parent's context, the child is the parent's own creation,
    and no directory, profile or token becomes reachable that was not
    reachable before — so there is no unlock to write in ``~/.claude-launcher/.claunch.yaml``,
    only two things to be true.

    The first is the harness: only the same harness can read its transcript.
    The second is the
    directory, and it is the one that surprises people. Claude Code keeps
    transcripts **per working directory** (see
    :func:`claude_launcher.worktree.resolve`), so the parent's conversation
    only resolves where the parent held it. A child sent to a workspace or
    cut a worktree of its own would look for that conversation in a directory
    it was never written to and wake up with nothing — a fork in name, empty
    in fact. That is refused here rather than launched: an empty child that
    was asked to inherit everything is the failure nobody would think to look
    for.
    """
    parent_harness = parent.get("harness")
    if not harnesses.supports_conversation_fork(parent_harness):
        raise SpawnDenied(
            f"'fork' is not supported for the {parent_harness!r} harness yet: "
            "claunch has no way to copy its conversation; spawn without 'fork'"
        )
    if (
        parent_harness not in ("claude", "codex")
        or child.get("harness") != parent_harness
    ):
        raise SpawnDenied(
            "'fork' requires the same claude or codex harness as the parent; "
            f"cannot copy {parent_harness!r} into {child.get('harness')!r}"
        )
    moved = [k for k in _MOVES_THE_CHILD if request.get(k)]
    if moved:
        raise SpawnDenied(
            f"'fork' cannot be combined with {moved[0]!r}: claude keeps "
            "transcripts per working directory, so the parent's conversation "
            "only opens where the parent held it — a child started elsewhere "
            "would find nothing and boot empty. Fork the conversation and "
            "stay put, or move the child and let it start fresh"
        )
    conversation = str(parent.get("conversation_id") or "")
    if not conversation:
        raise SpawnDenied(
            "the parent has no conversation to fork: it steers its own with "
            "harness args, or it opened the harness picker and nothing is "
            "pinned yet — spawn without 'fork'"
        )
    if not _on_disk(parent):
        raise SpawnDenied(
            f"the parent's conversation {conversation} has no transcript on "
            "disk yet — the harness must write a conversation before it "
            "can be copied. "
            "Let the parent take a turn, then fork"
        )
    # Only a validated conversation copy inherits this. It is not a spawn
    # request override or a general inherited env variable.
    child["fork_affinity"] = parent.get("fork_affinity") or parent.get("name")
    if child["harness"] == "codex":
        from .daemon.harness import without_restore_subcommand

        # Codex mints the copy's UUID. The manager snapshots rollouts before
        # launch and pins the new UUID; never pin the source UUID as the copy.
        # A child on another profile finds the rollout there only after
        # carry_forked_conversation copies it in; the parent's own copy,
        # checked above, is then the thing that has to exist.
        if _same_profile(child, parent) and not _on_disk({**child, "conversation_id": conversation}):
            raise SpawnDenied("the parent's Codex conversation is not in the child's profile")
        args = without_restore_subcommand(child["args"], "resume")
        args = without_restore_subcommand(args, "fork")
        child["args"] = [*args, "fork", conversation]
        return
    # Spelled as the two fields the harness already knows how to launch:
    # `--resume <id> --fork-session`. normalize() then pins the child a fresh
    # conversation id of its own, so the copy is restorable like any other.
    child["resume"] = conversation
    child["fork_session"] = True



def stack_base(cwd: str, parent: str, request: dict, *, parent_cwd: str = "") -> str:
    """The branch a child's new checkout should begin on when nobody said.

    ``make_worktree`` cuts a child's branch from the trunk unless its caller
    names a start, and a tree only records ``base_branch`` when a start was
    named and really cut a branch (claunch-fnu6g A, claunch-lf9ks.1.1).
    Callers that *do* have a working branch of their own — a worker spawning
    a child that belongs on its branch — had to spell
    ``rebase_onto`` by hand in prose, and a caller that forgot left a tree the
    landing rule cannot read (claunch-lf9ks). This is that decision, in one
    place, for every spawn caller.

    It answers the branch the parent is working on, and only when that is
    really its line of work. The evidence is three facts, and a branch name
    is not one of them (claunch-lf9ks rework — a name is typed by a person,
    and matching a session prefix does not make a branch a stack):

    * it stands in a **linked worktree**. A session working in the main
      checkout has no worktree branch of its own, and cutting a child from
      whatever that checkout has checked out is exactly the leak
      claunch-spawn-base-head-3jjn names: a main checkout off the trunk would
      quietly become every child's base. The main checkout's HEAD is never a
      base.
    * that checkout's branch is **not the trunk** (``master``/``main``,
      :data:`claunch_launcher.reposync.DEFAULT_BRANCHES`). A checkout on the
      trunk is working where everyone works; nothing is stacked on it.
    * the child's cflow input ``relation`` is explicitly ``stacked``. An
      independent child lands in the leader's queue on the trunk, so stacking
      it on its parent would route its landing to the wrong target. An absent
      or empty value is not stacked either (claunch-7l7z7): the run is born
      with an empty input and decides it at goal setting (intake), so a
      checkout cut before that decision must not pin a base — and with it a
      landing target — the run has not chosen yet. A caller that wants the
      stack says ``relation: stacked``.
    * the branch still exists in the repository the child is being cut in.
      A child moved to another workspace is cut in that workspace's
      repository, where the parent's branch may not exist at all — there is
      nothing to start from, so nothing is claimed.

    The first two facts are read in the **parent's own checkout**
    (``parent_cwd``), not in the directory the child arrives in. A child sent
    to another workspace is cut in a checkout that stands elsewhere, on a
    branch of its own; reading that checkout would name the arrival's branch
    as the base and record it as the stack the child belongs on
    (claunch-lf9ks.5). The existence check stays in the arrival repository
    (``cwd``) — that is the one place the branch has to be usable.

    A parent whose branch is not named after it is still a parent with a
    branch: a person may have checked the session out on ``s7435-y-slug`` or
    any other name, and the stack is the fact of the checkout, not the
    spelling. ``stack_base`` therefore never reads the name.

    Empty means "no base", which is what a caller that names nothing gets
    today: the checkout is cut as before and no ``base_branch`` is recorded.
    """
    if str(request.get("rebase_onto") or "") or str(request.get("branch_from") or ""):
        return ""
    inputs = request.get("cflow_inputs")
    if not (isinstance(inputs, dict)
            and str(inputs.get("relation") or "") == "stacked"):
        return ""
    parent = str(parent or "")
    if not parent or not cwd:
        return ""
    where = str(parent_cwd or cwd)
    if not worktree_mod.is_linked_worktree(where):
        return ""
    branch = worktree_mod.current_branch(Path(where))
    if not branch or branch in TRUNK_BRANCHES:
        return ""
    if not _branch_here(cwd, branch):
        return ""
    return branch


def cuts_new_branch(cwd: str, name: str) -> bool:
    """Whether ``make_worktree`` would cut a new branch of ``name`` in ``cwd``.

    The same question the tree record answers (claunch-lf9ks.1.1): a checkout
    or branch that already exists is reused and ignores the start, so no
    ``base_branch`` is recorded for it. The approval card asks this before it
    shows a derived start, which keeps the display and the record from
    disagreeing. The rule itself lives in :func:`claude_launcher.worktree.create`.
    """
    return worktree_mod.cuts_new_branch(cwd, name)


def _branch_here(cwd: str, branch: str) -> bool:
    """Whether ``branch`` is a local branch of the repository ``cwd`` is in."""
    try:
        done = subprocess.run(
            ["git", "-C", cwd, "show-ref", "--verify", "--quiet",
             f"refs/heads/{branch}"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def make_worktree(
    child: dict, request: dict, *, parent: str = "", name: str = "",
    parent_cwd: str = "",
) -> dict:
    """Cut the checkout ``check`` recorded, and point the child at it.

    Split from :func:`check` because they answer different questions and fail
    at different costs. ``check`` decides what a child *may* be, and a
    decision leaves nothing on disk; this makes a directory, so it runs once
    the request has already passed everything that could refuse it -- a
    worktree left behind by a spawn that was denied afterwards would be
    litter nobody asked for and nobody would find.

    It is cut from ``child["cwd"]``, which is the parent's directory or the
    workspace that replaced it, so "a worktree of the workspace I sent it to"
    means what it says. ``rebase_onto`` puts the checkout on that branch: a
    *reused* one is rebased onto it first (see
    :func:`claude_launcher.worktree.rebase`), a fresh one is cut from it
    instead of from the trunk -- which is how a nested worker's branch is
    made to begin on its parent's branch (a stacked pull request).
    ``branch_from`` names that start for a *new* checkout only -- a branch,
    a commit or another worktree -- and refuses a name that already exists
    (see :func:`claude_launcher.worktree.resolve`).

    A caller that names no start gets one derived from its own branch when it
    has one (:func:`stack_base`) -- and only when the request asks for a stack
    explicitly: ``cflow_inputs.relation`` is ``stacked``. An absent or empty
    relation is not a stack (claunch-7l7z7); its run is cut from the trunk and
    decides the relation later, at goal setting. The derived value is passed as
    ``cut_from``, so it applies only to a branch that is being cut: a checkout
    that already exists keeps its branch and is never rebased by a guess. For
    the same reason the record carries a base only where one was applied -- a
    reused checkout, or a branch that already existed, records no ``base_branch``
    (claunch-lf9ks.1.1). ``cuts_new_branch`` is that question, and the
    approval card asks it so the start it shows is the one recorded.
    ``parent_cwd`` is the parent's own checkout, which is where that branch
    is read —
    ``child["cwd"]`` may already have been replaced by the workspace the child
    is being sent to (claunch-lf9ks.5).

    **This is the one place a child gets a directory that is nobody's
    workspace**, and it is allowed for the same reason ``allow_workspace`` is:
    the checkout is derived from the repository the parent is already in, not
    a path an agent named. What it buys is the thing a fleet needs and a
    shared checkout cannot give -- two children of one parent editing the
    same repository without editing each other's files.

    ``parent`` and ``name`` are the two session names, and they are what
    :data:`AUTO_WORKTREE` is resolved with -- which is why the manager settles
    the child's name *before* calling this rather than letting
    :meth:`~claude_launcher.daemon.manager.Manager.stage` invent one after.
    """
    wanted = child.pop("worktree", "")
    if not wanted:
        return child
    if wanted == AUTO_WORKTREE:
        wanted = worktree_mod.child_name(parent, name)
    rebase_onto = str(request.get("rebase_onto") or "")
    branch_from = str(request.get("branch_from") or "")
    # What the caller named wins; a derived start only fills a silence and
    # only cuts a branch that does not exist yet (see stack_base).
    derived = "" if (rebase_onto or branch_from) else stack_base(
        str(child.get("cwd") or ""), parent, request, parent_cwd=parent_cwd)
    tree = worktree_mod.resolve(
        child.get("cwd") or "",
        wanted,
        rebase_onto=rebase_onto,
        branch_from=branch_from,
        cut_from=derived,
    )
    if tree is not None:
        child["cwd"] = str(tree.path)
        # The daemon's record of where this child works and what its tree was
        # cut from (claunch-fnu6g A); the manager makes the child its owner.
        # Only what was APPLIED is a base (claunch-lf9ks.1.1): a reused
        # checkout keeps its branch and ignores ``cut_from``, and a branch
        # that already exists is checked out as it stands, so the derived
        # default is not a fact about either. ``Worktree`` carries the start
        # of a branch it really cut (``cut_from``) and the explicit fields
        # only where they were used (``rebased``/``branched_from``).
        base = tree.rebased or tree.branched_from or tree.cut_from
        child["location"] = {
            "path": str(tree.path),
            "source": "spawn-worktree",
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            **({"base_branch": base} if base else {}),
            "base_commit": _base_commit(str(tree.path)),
        }
    return child


def _base_commit(path: str) -> str:
    """The commit a fresh checkout starts at (its HEAD when it was cut)."""
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""

def capabilities(
    policy: SpawnPolicy,
    *,
    depth: int,
    parent: Optional[dict] = None,
) -> dict:
    """What this session may spawn right now — the report the MCP tool shows.

    Answering "can I, and with what" in one place means an agent does not have
    to provoke a :class:`SpawnDenied` to find out.

    ``parent`` is the parent's own definition, and it is optional because most
    of this report is the policy's alone. Only ``fork`` needs it: whether
    there is a conversation to copy is a fact about that one session, not
    about what the user unlocked.
    """
    blocked = []
    if not policy.enabled:
        blocked.append("spawning is disabled (spawn.enabled)")
    if depth >= policy.max_depth:
        blocked.append(f"depth limit reached ({depth}/{policy.max_depth})")
    report = {
        "can_spawn": not blocked,
        "blocked_by": blocked,
        "depth": depth,
        "max_depth": policy.max_depth,
        "may_choose": sorted(
            [key for key, gate in _GATED_FIELDS if getattr(policy, gate)]
            # Always choosable: it removes a credential rather than granting
            # one, so no unlock stands in front of it.
            + ["null_token"]
            # Ungated too, but conditional on the parent rather than on the
            # policy: forking copies a conversation, and a parent that holds
            # none has nothing to offer. Reported only when it would work, so
            # an agent reading this list does not have to try it to find out.
            + (["fork"] if can_fork(parent) else [])
        ),
        # The model rule in one sentence, by the policy in force
        # (claunch-ie4cv): an agent that reads this report before spawning
        # learns that leaving the model out is the request that gets cancelled.
        "model_rule": (
            "name 'model': 'large' (code changes, multi-step work), 'medium' "
            "(somewhat hard tasks) or 'small' (lookups, light chores) on every "
            "spawn; no model, 'default', 'xlarge' or an unverified name waits for "
            "the person and is cancelled unanswered"
            if policy.allow_args else
            "you cannot name a model (spawn.allow_args is false), so every spawn "
            "you make waits for the person's approval and is cancelled unanswered"
        ),
        # Compatibility field for older clients. Harness selection itself is
        # gone; an allowed profile may still resolve to a different harness.
        "spawnable_harnesses": [],
    }
    if policy.allow_profile:
        # The values, not just the field names, same reason as workspaces
        # below: profile names live in a registry the agent cannot see, and
        # unlocking profile/borrow without naming the options would leave it
        # guessing.
        profiles = profile_mod.list_all()
        report["profiles"] = [p.name for p in profiles]
        selectors = []
        options = []
        errors = {}
        for p in profiles:
            try:
                allowed = harness_policy.allowed_names(p)
            except (
                harness_policy.HarnessPolicyError,
                lineage.LineageError,
                providers.ProviderError,
            ) as exc:
                errors[p.name] = str(exc)
                continue
            default_name = None
            try:
                default_name = lineage.effective_harness(p)
                default_selector = f"{p.name}:{default_name}"
                selectors.append(default_selector)
                options.append(
                    {
                        "value": default_selector,
                        "label": f"{p.name}/{default_name}",
                        "profile": p.name,
                        "harness": default_name,
                        "default": True,
                    }
                )
            except (
                harness_policy.HarnessPolicyError,
                lineage.LineageError,
                providers.ProviderError,
            ) as exc:
                # The actual creation path still fails closed. The capability
                # report names malformed profile policy instead of taking the
                # whole child form down or offering unrestricted selectors.
                errors[p.name] = str(exc)
            for name in allowed:
                if name == default_name:
                    continue
                selector = f"{p.name}:{name}"
                selectors.append(selector)
                options.append(
                    {
                        "value": selector,
                        "label": f"{p.name}/{name}",
                        "profile": p.name,
                        "harness": name,
                        "default": False,
                    }
                )
        report["profile_selectors"] = selectors
        report["profile_options"] = options
        if errors:
            report["profile_errors"] = errors
    if policy.allow_workspace:
        # The values, not just the field name. Everything else in
        # ``may_choose`` is something the agent already knows how to spell;
        # a workspace name only exists in a registry it cannot see, so
        # naming the field without listing the options would leave it
        # guessing — the one thing the registry exists to prevent.
        report["workspaces"] = [w.to_dict() for w in workspaces.list_all()]
    # Always listed: filing a child under a project is not gated, and the
    # names only exist in a registry the agent cannot see.
    report["projects"] = [p.to_dict() for p in projects.list_all()]
    return report
