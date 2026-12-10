"""Work spec: one YAML document that sets up a whole job — mesh, agents, issues.

A *work spec* describes a complex job the way gds6's issue-gen hands it over
(a frame epic, work tasks with per-task contracts, a dependency graph, open
decisions, the human's share), plus the part issue-gen does not produce: who
does it. The agent tree — a leader, optional sub-leads (nested workers running
a ``stack`` sub run), workers, reviewers, and workers carrying a subrole
prompt — the reference materials, and the cross-task contracts.

Importing a spec is meant to build all of it in one go. This module is the
front half of that importer and has no side effects:

* :func:`load` reads YAML text into a plain dict;
* :func:`validate` returns every problem it finds (empty list = valid);
* :func:`plan` resolves the import-time choice of leader (``own`` — spawn a
  new leader session for this spec's mesh — or ``shared:<session>`` — join an
  existing leader into it, so that session leads several meshes at once) and
  returns the ordered list of actions an executor would perform;
* :func:`locate` maps each :func:`validate` line back to the YAML line it is
  about, and :func:`preview` lays out the sessions and the work a valid spec
  describes — what the 명세 import modal shows before any leader is chosen.

The format, the mapping onto claunch's mesh/spawn/beads/cflow, and the
conflicts a shared leader accepts are documented in ``docs/work-spec.md``.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

import yaml

from .daemon import mesh_roles

SPEC_VERSION = 1

#: agent kind -> (mesh role, default workflow). ``sub-lead`` is the "2nd
#: leader": a mesh allows one exclusive leader, so the second command line is
#: a worker that drives a ``stack`` sub run and collects its children.
KINDS: Dict[str, tuple] = {
    "sub-lead": ("worker", "improv-worker"),
    "worker": ("worker", "improv-worker"),
    "reviewer": ("reviewer", ""),
    # A coordinator runs improv-coordinator-v2: a worker-role session that
    # keeps the user's requirements and hands each job to a member. Like a
    # sub-lead it holds children and an epic; unlike one it is usually the
    # top of its tree (``parent: none``) -- the fleet presets' root.
    "coordinator": ("worker", "improv-coordinator-v2"),
}
#: Kinds that hold children (and so may hold an epic).
HOLDERS = ("leader", "sub-lead", "coordinator")
LEADER_ID = "leader"
#: ``agents[].parent`` value for a top-level session: the import creates it
#: the way the New session form does (a profile, no parent).
TOP = "none"
#: ``agents[].start_issue``: what an agent with no queued issue starts on --
#: ``none`` (no issue, wait for instructions) or ``pending`` (an issue its
#: parent names later; the daemon's ``existing-pending``, claunch-5p2j4).
START_ISSUES = ("none", "pending")
#: ``none``: the spec has no leader of its own (a fleet whose root is a
#: top-level coordinator). Independent landings go to the mesh's leader, if
#: it has one.
LEADER_MODES = ("ask", "own", "shared", "none")
MESH_MODES = ("new", "attach")
ISSUE_TYPES = ("epic", "task", "bug", "doc", "chore", "feature")
REF_KINDS = ("file", "url", "text", "issue")
CONTRACT_KINDS = ("seam", "event", "store", "interface", "policy")
#: gds6 ``WorkContract`` keys (issue-gen/src/impact.ts) — carried verbatim.
#: ``checks``: gds6's completion measurements (gds6-szil.23.2); claunch
#: accepts the key and carries it without checking what it says
#: (claunch-982f3).
WORK_CONTRACT_KEYS = (
    "accept", "stores", "seams", "events", "gates", "allowlist", "done_when",
    "checks",
)
#: spawn.max_depth's default — the leader is depth 0.
MAX_DEPTH = 3
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
#: A beads id as br mints them: a project prefix, a dash, a short base36
#: suffix, and optionally dotted children (``gds6-sdf2.1``, ``claunch-7r1qr``).
#: Deliberately tighter than "any string": a typo'd id must fail here, where
#: the error names the key, rather than at the board write.
_BEAD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

_TOP = {
    "spec", "name", "title", "source", "workspace", "workspace_path",
    "project", "mesh", "leader", "roles", "subroles", "agents", "references",
    "contracts", "issues", "decisions", "human_steps",
    # ``planner``: the planning tool this spec came from (a milestone spec).
    "planner",
}
_AGENT = {
    "id", "kind", "parent", "handle", "role", "subroles", "workflow",
    "profile", "model", "harness", "worktree", "task", "connect",
    "inputs", "start_issue",
    # ``prompt_packs``: pack ids the session's opening carries beside the
    # workspace's and its role's (claunch-po8mi -- a Fleet preset node's).
    "prompt_packs",
}
_ISSUE = {
    "key", "type", "title", "priority", "parent", "goal", "scope",
    "done_when", "blocked_by", "assignee", "review", "labels", "refs",
    "contracts", "contract", "rule_ids", "changes", "size",
    # ``beads``: adopt an existing issue instead of creating one — an id,
    # not a list, because one spec key stands for one board issue.
    "beads",
    # ``todos``: structure the import hands the session — plain strings,
    # with no ``prev``/``status`` sub-structure.
    "todos",
    # ``fingerprint``: what the issue's scope is, as the generator hashed it.
    # A rerun with the same key and another fingerprint is refused.
    "fingerprint",
}

#: ``planner:`` -- the connection to the planning tool a milestone spec came
#: from. claunch checks that these are present and passes them on; it does not
#: read them. ``format`` is an integer, the rest non-empty strings. Other keys
#: are carried as they are. ``command`` (the gds6-worker command of contract
#: v1) is one of them since planner contract v2 (claunch-n73rk): the scope
#: workflow calls the planner's HTTP endpoints itself, so a spec without it
#: is whole.
PLANNER_REQUIRED = (
    "format", "kind", "server", "workspace", "project", "milestone",
    "base_branch", "integration_branch",
)
#: Keys an older spec carried that claunch no longer reads (claunch-2qae0).
#: ``repo`` named the code repository by a path on the planner's machine; the
#: repository is now the registered path of the spec's own ``workspace:``
#: (the directory whose board holds the milestone), so a path that exists
#: only on another machine cannot fail a launch here. A spec that still
#: carries it is accepted; the key is dropped from what the epic records and
#: from the planner comparison between imports.
PLANNER_IGNORED = ("repo",)
#: The key of a milestone spec's epic: its external ref is
#: ``spec:<name>:milestone`` and its body records the ``planner`` block.
MILESTONE_KEY = "milestone"
#: A key segment that names a credential. A spec is a document people pass
#: around and the import copies ``planner`` into an issue body, so a secret
#: there would be published on the board. Matched per segment of the key
#: (split on ``_ - .`` and case), so ``author`` is not caught by ``auth`` as a
#: substring would. ``tokens`` is not in the set: in ``max_tokens`` or
#: ``tokens_per_run`` it is a count, not a credential. ``docs/work-spec.md``
#: lists this set; ``tests/test_workspec_milestone.py`` holds the two equal.
_CREDENTIAL_SEGMENTS = {
    "token", "secret", "secrets", "password", "passwd", "pwd",
    "credential", "credentials", "auth", "authorization", "cookie",
    "cookies", "bearer", "apikey",
}
_CREDENTIAL_PAIRS = {("api", "key"), ("private", "key"), ("access", "key")}


class SpecError(Exception):
    """The document is not YAML, or not a mapping."""


def load(text: str) -> dict:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SpecError(f"not valid YAML: {exc}") from None
    if not isinstance(doc, dict):
        raise SpecError("a work spec must be a mapping")
    return doc


def _list(doc: dict, key: str) -> list:
    value = doc.get(key)
    return value if isinstance(value, list) else []


def _unknown(errs: List[str], where: str, body: dict, allowed: set) -> None:
    extra = sorted(set(body) - allowed)
    if extra:
        errs.append(f"{where}: unknown key(s) {', '.join(extra)}")


def _cycle(edges: Dict[str, List[str]]) -> Optional[List[str]]:
    """A cycle in ``edges`` (node -> successors), or None."""
    state: Dict[str, int] = {}
    stack: List[str] = []

    def visit(node: str) -> Optional[List[str]]:
        state[node] = 1
        stack.append(node)
        for nxt in edges.get(node, ()):
            if state.get(nxt) == 1:
                return stack[stack.index(nxt):] + [nxt]
            if nxt not in state:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in sorted(edges):
        if node not in state:
            found = visit(node)
            if found:
                return found
    return None


def _ids(errs: List[str], items: list, key: str, what: str, pattern) -> set:
    seen: set = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            errs.append(f"{what}[{i}]: must be a mapping")
            continue
        value = str(item.get(key) or "")
        if not pattern.match(value):
            errs.append(f"{what}[{i}]: bad or missing {key} {value!r}")
        elif value in seen:
            errs.append(f"{what}: duplicate {key} {value!r}")
        seen.add(value)
    return seen


#: Fields whose value must be a mapping / a list of strings. Checked before
#: anything else reads them, so a generator's malformed output is reported
#: as an error line instead of crashing the validator (or, for a string where
#: a list belongs, being iterated letter by letter).
_TOP_MAPS = ("source", "mesh", "leader", "roles", "subroles", "planner")
_TOP_LISTS = ("agents", "references", "contracts", "issues", "decisions",
              "human_steps")
_STR_LISTS = {
    "agents": ("subroles", "connect"),
    "contracts": ("parties", "refs"),
    "issues": ("blocked_by", "refs", "contracts", "labels", "rule_ids",
               "todos"),
    "decisions": ("gates",),
}
#: Scalar fields the validator compares, hashes or formats. A list or mapping
#: there (``kind: [worker]``) is unhashable in a set lookup and crashed with
#: TypeError; it is reported here instead. ``priority`` alone is an integer
#: (bool excluded -- ``True`` is an int to Python, not a priority).
_STR_TOP = {"name": "name", "title": "title", "workspace": "workspace",
            "project": "project", "workspace_path": "workspace_path"}
_STR_NESTED = {
    "mesh": ("mode", "name"),
    "leader": ("mode",),
    "leader.own": ("name", "workflow"),
    "leader.shared": ("handle",),
}
_STR_ITEMS = {
    "agents": ("id", "kind", "parent", "role", "handle", "workflow",
               "profile", "model", "start_issue"),
    "references": ("id", "kind", "file", "url", "text", "issue"),
    "contracts": ("id", "kind", "title", "text"),
    "issues": ("key", "type", "title", "parent", "assignee", "review",
               "goal", "size", "beads", "fingerprint"),
    "decisions": ("key", "question", "owner", "recommended"),
}


def _scalars(doc: dict) -> List[str]:
    errs: List[str] = []
    ver = doc.get("spec")
    if ver is not None and (isinstance(ver, bool) or not isinstance(ver, int)):
        errs.append("spec: must be an integer")
    for key in _STR_TOP:
        if doc.get(key) is not None and not isinstance(doc[key], str):
            errs.append(f"{key}: must be a string")
    for path, fields in _STR_NESTED.items():
        node = doc
        for part in path.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            continue
        for f in fields:
            if node.get(f) is not None and not isinstance(node[f], str):
                errs.append(f"{path}.{f}: must be a string")
    subroles = doc.get("subroles")
    for name, body in (subroles.items() if isinstance(subroles, dict) else ()):
        if isinstance(body, dict) and body.get("prompt") is not None \
                and not isinstance(body["prompt"], str):
            errs.append(f"subroles.{name}.prompt: must be a string")
    for block, fields in _STR_ITEMS.items():
        items = doc.get(block)
        if not isinstance(items, list):
            continue
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            for f in fields:
                if item.get(f) is not None and not isinstance(item[f], str):
                    errs.append(f"{block}[{i}].{f}: must be a string")
            if block == "issues":
                prio = item.get("priority")
                if prio is not None and (isinstance(prio, bool)
                                         or not isinstance(prio, int)):
                    errs.append(f"issues[{i}].priority: must be an integer")
    return errs


def _shape(doc: dict) -> List[str]:
    errs: List[str] = []
    for key in _TOP_MAPS:
        if doc.get(key) is not None and not isinstance(doc[key], dict):
            errs.append(f"{key}: must be a mapping")
    for key in _TOP_LISTS:
        if doc.get(key) is not None and not isinstance(doc[key], list):
            errs.append(f"{key}: must be a list")
    leader = doc.get("leader")
    if isinstance(leader, dict):
        for key in ("own", "shared"):
            if leader.get(key) is not None and not isinstance(leader[key], dict):
                errs.append(f"leader.{key}: must be a mapping")
        shared = leader.get("shared")
        if isinstance(shared, dict):
            cands = shared.get("candidates")
            if cands is not None and not (
                isinstance(cands, list) and all(isinstance(c, str) for c in cands)
            ):
                errs.append("leader.shared.candidates: must be a list of strings")
    for block, fields in _STR_LISTS.items():
        items = doc.get(block)
        if not isinstance(items, list):
            continue
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue  # reported by _ids with the block's own wording
            for f in fields:
                v = item.get(f)
                if v is not None and not (
                    isinstance(v, list) and all(isinstance(x, str) for x in v)
                ):
                    errs.append(f"{block}[{i}].{f}: must be a list of strings")
    for i, a in enumerate(doc.get("agents") if isinstance(doc.get("agents"), list) else []):
        if isinstance(a, dict) and a.get("inputs") is not None \
                and not isinstance(a["inputs"], dict):
            errs.append(f"agents[{i}].inputs: must be a mapping")
    for i, it in enumerate(doc.get("issues") if isinstance(doc.get("issues"), list) else []):
        if isinstance(it, dict) and it.get("contract") is not None \
                and not isinstance(it["contract"], dict):
            errs.append(f"issues[{i}].contract: must be a mapping")
    errs.extend(_scalars(doc))
    return errs


def _workspace_path_mismatch(doc: dict) -> Optional[str]:
    """The error line for a ``workspace_path`` that contradicts the registry,
    or None when the two agree or there is nothing to compare.

    Two branches, and they are deliberately different (claunch-e6iew §1):

    * **The name is registered** — the registry is the record, so the spec's
      ``workspace_path`` must agree with it. A different directory is a
      contradiction: one of the two is a mistake, and importing would write a
      board into whichever the code happened to prefer.
    * **The name is not registered** — there is nothing to compare against.
      ``workspace_path`` is then only a *candidate* for the approval card
      (§4), and the server checks the directory itself at that point; a spec
      must not fail validation merely for naming a directory this machine has
      not been told about yet. Reading it as "unregistered means invalid"
      would refuse every first import from another machine.

    A spec with no ``workspace_path`` never fails on this axis: there is no
    claim to check, and §4 falls back to the name.
    """
    raw = doc.get("workspace_path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    name = str(doc.get("workspace") or "").strip()
    if not name:
        # A path with no name says where, not what: the import has no
        # workspace to write under, and board_dir() refuses on its own.
        return None
    from . import workspaces
    try:
        found = workspaces.get(name)
    except Exception:  # an unreadable registry is "not registered"
        found = None
    if found is None:
        return None
    from pathlib import Path
    try:
        claimed = workspaces.normalize_path(raw)
    except workspaces.WorkspaceError:
        return f"workspace_path: unusable path {raw!r}"
    if not workspaces._same_path(found.path, claimed):
        return (f"workspace_path: the spec says {claimed}, but workspace "
                f"{name!r} is registered at {found.path} — the registry is "
                "the record; drop workspace_path or fix it")
    return None


def _credential_key(key: str) -> bool:
    parts = [p for p in re.split(r"[_.\-\s]+|(?<=[a-z])(?=[A-Z])", key) if p]
    low = [p.lower() for p in parts]
    if any(p in _CREDENTIAL_SEGMENTS for p in low):
        return True
    return any(pair in _CREDENTIAL_PAIRS for pair in zip(low, low[1:]))


def _credential_paths(value, path: str) -> List[str]:
    """Every key path under ``value`` whose name is a credential's."""
    out: List[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            here = f"{path}.{k}"
            if _credential_key(str(k)):
                out.append(here)
            out.extend(_credential_paths(v, here))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            out.extend(_credential_paths(v, f"{path}[{i}]"))
    return out


def _planner_errors(planner: dict) -> List[str]:
    """``planner:`` is checked, not read: the required fields are there and
    hold the right kind of value, and nothing in it is a credential."""
    errs: List[str] = []
    for key in PLANNER_REQUIRED:
        value = planner.get(key)
        if key == "format":
            if isinstance(value, bool) or not isinstance(value, int):
                errs.append("planner.format: required, an integer")
        elif not isinstance(value, str) or not value.strip():
            errs.append(f"planner.{key}: required, a non-empty string")
    for path in _credential_paths(planner, "planner"):
        errs.append(f"{path}: credentials are not carried in a spec — the "
                    "worker gets them from its own environment")
    server = planner.get("server")
    if isinstance(server, str) and re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]*@",
                                            server):
        errs.append("planner.server: the address carries a user name or "
                    "password (user@host) — drop it")
    return errs


def planner_record(planner: dict) -> dict:
    """``planner`` as it is compared between imports: a YAML round trip, so
    the comparison is between the values a body records, not Python types.
    The :data:`PLANNER_IGNORED` keys are left out."""
    kept = {k: v for k, v in (planner or {}).items() if k not in PLANNER_IGNORED}
    return yaml.safe_load(yaml.safe_dump(kept, allow_unicode=True,
                                         sort_keys=True)) or {}


def _milestone_errors(doc: dict, issues: list) -> List[str]:
    """A spec with ``planner`` is a milestone spec: it holds one epic of key
    ``milestone``, and every issue it creates hangs directly under it — the
    scheduler reads the epic's children without recursion."""
    errs: List[str] = []
    by_key = {str(i.get("key")): i for i in issues if isinstance(i, dict)}
    epic = by_key.get(MILESTONE_KEY)
    if epic is None:
        return [f"issues: a spec with planner needs an epic of key "
                f"{MILESTONE_KEY!r} (its milestone epic)"]
    where = f"issues.{MILESTONE_KEY}"
    if epic.get("type", "task") != "epic":
        errs.append(f"{where}.type: the milestone issue is an epic")
    if epic.get("parent") is not None:
        errs.append(f"{where}.parent: the milestone epic has no parent")
    if epic.get("beads"):
        errs.append(f"{where}.beads: the milestone epic is created by its "
                    "spec (it records the planner block), not adopted")
    scopes: List[str] = []
    chores: List[str] = []
    for key, it in by_key.items():
        if key == MILESTONE_KEY or it.get("beads"):
            continue
        kind = it.get("type", "task")
        if kind == "epic":
            errs.append(f"issues.{key}.type: a milestone spec holds one epic "
                        f"({MILESTONE_KEY!r})")
            continue
        if it.get("parent") != MILESTONE_KEY:
            errs.append(f"issues.{key}.parent: must be {MILESTONE_KEY!r} in "
                        "a spec with planner")
        if kind == "task":
            # A scope: the scheduler's fixed query reads `--type task`, and
            # a rerun compares its fingerprint before any write.
            scopes.append(key)
            if it.get("fingerprint") is None:
                errs.append(f"issues.{key}.fingerprint: a scope of a "
                            "milestone spec carries its fingerprint")
        elif kind == "chore":
            chores.append(key)
            if it.get("assignee") != "human":
                errs.append(f"issues.{key}.assignee: the chore of a milestone "
                            "spec is the human's whole-milestone check "
                            "(assignee: human)")
        else:
            errs.append(f"issues.{key}.type: a milestone spec holds scopes "
                        "(task) and at most one human check (chore), not "
                        f"{kind!r}")
    if len(chores) > 1:
        errs.append(f"issues: a milestone spec holds at most one human check "
                    f"(chore), not {len(chores)}: {', '.join(chores)}")
    for key in chores:
        # The check opens only when every scope is closed: it is blocked by
        # all of them, or it would open while a scope is still running.
        have = {str(d) for d in (by_key[key].get("blocked_by") or [])}
        missing = [s for s in scopes if s not in have]
        if missing:
            errs.append(f"issues.{key}.blocked_by: the human check waits for "
                        f"every scope; missing {', '.join(missing)}")
    return errs


def validate(doc: dict) -> List[str]:
    """Every problem in ``doc``; an empty list means it can be planned."""
    if not isinstance(doc, dict):
        return ["spec: must be a mapping"]
    errs: List[str] = _shape(doc)
    if errs:
        return errs
    _unknown(errs, "spec", doc, _TOP)
    if doc.get("spec") != SPEC_VERSION:
        errs.append(f"spec: version must be {SPEC_VERSION}")
    if not _SLUG.match(str(doc.get("name") or "")):
        errs.append("name: lowercase slug [a-z0-9-] required")
    mismatch = _workspace_path_mismatch(doc)
    if mismatch:
        errs.append(mismatch)

    mesh = doc.get("mesh") or {}
    if mesh.get("mode", "new") not in MESH_MODES:
        errs.append(f"mesh.mode: one of {', '.join(MESH_MODES)}")
    if mesh.get("mode") == "attach" and not mesh.get("name"):
        errs.append("mesh.name: required when mode is attach")

    leader = doc.get("leader") or {}
    mode = leader.get("mode", "ask")
    if mode not in LEADER_MODES:
        errs.append(f"leader.mode: one of {', '.join(LEADER_MODES)}")
    if mesh.get("mode") == "attach" and mode == "own":
        errs.append(
            "leader.mode: own is impossible with mesh.mode attach — the "
            "existing mesh already has its leader"
        )

    # Roles: the spec's `roles:` is a mesh role-set upload, validated by the
    # same parser the daemon uses, so a spec cannot carry a vocabulary the
    # mesh would refuse.
    roleset = None
    try:
        roleset = mesh_roles.resolve(doc.get("roles") or None)
    except mesh_roles.RoleError as exc:
        errs.append(f"roles: {exc}")

    subroles = doc.get("subroles") or {}
    if not isinstance(subroles, dict):
        errs.append("subroles: must be a mapping name -> {prompt}")
        subroles = {}
    for name, body in subroles.items():
        if not isinstance(body, dict) or not str(body.get("prompt") or "").strip():
            errs.append(f"subroles.{name}: a prompt is required")
        # The import registers each subrole as a mesh role of that name (a
        # subrole must be a role the vocabulary knows), so it must not shadow
        # one that already means something else.
        if roleset is not None and roleset.canonical(str(name)) is not None:
            errs.append(f"subroles.{name}: collides with the mesh role "
                        f"{roleset.canonical(str(name))!r}")

    agents = _list(doc, "agents")
    agent_ids = _ids(errs, agents, "id", "agents", _SLUG)
    if LEADER_ID in agent_ids:
        errs.append(f"agents: {LEADER_ID!r} is reserved for the leader block")
    known_agents = agent_ids | {LEADER_ID}
    parents: Dict[str, str] = {}
    kind_of: Dict[str, str] = {LEADER_ID: "leader"}
    for a in agents:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("id") or "")
        where = f"agents.{aid}"
        _unknown(errs, where, a, _AGENT)
        kind = a.get("kind", "worker")
        if kind not in KINDS:
            errs.append(f"{where}.kind: one of {', '.join(KINDS)}")
            continue
        kind_of[aid] = kind
        parent = str(a.get("parent") or LEADER_ID)
        if parent == TOP:
            if kind == "reviewer":
                errs.append(f"{where}.parent: a reviewer answers asks in "
                            "someone's tree; it cannot be a top-level session")
        elif parent not in known_agents:
            errs.append(f"{where}.parent: unknown agent {parent!r}")
        elif parent == LEADER_ID and mode == "none":
            errs.append(f"{where}.parent: leader.mode is none -- there is no "
                        f"leader to hang it under (parent: {TOP} makes it a "
                        "top-level session)")
        parents[aid] = parent
        if a.get("worktree") is not None:
            # The spawn field's reading (claunch-ouvjx): auto | none | a
            # name. `worktree: true` is refused here, at check time, rather
            # than by the daemon halfway through an import.
            from . import worktree as worktree_mod
            try:
                worktree_mod.spawn_choice(a["worktree"])
            except worktree_mod.WorktreeError as exc:
                errs.append(f"{where}.worktree: {exc}")
        packs = a.get("prompt_packs")
        if packs is not None and (not isinstance(packs, list)
                                  or not all(isinstance(p, str) for p in packs)):
            errs.append(f"{where}.prompt_packs: a list of prompt pack ids")
        start = a.get("start_issue")
        if start is not None and start not in START_ISSUES:
            errs.append(f"{where}.start_issue: one of {', '.join(START_ISSUES)}")
        role = a.get("role") or KINDS[kind][0]
        if roleset is not None:
            try:
                canon = roleset.resolve(a.get("handle") or aid, role)
            except mesh_roles.RoleError as exc:
                errs.append(f"{where}.role: {exc}")
            else:
                if roleset.get(canon).exclusive:
                    errs.append(
                        f"{where}.role: {canon!r} is exclusive — the mesh's "
                        "one holder is the leader block; a second command "
                        "line is kind: sub-lead"
                    )
        for sr in a.get("subroles") or []:
            if sr not in subroles:
                errs.append(f"{where}.subroles: undefined subrole {sr!r}")
        for peer in a.get("connect") or []:
            if peer not in known_agents:
                errs.append(f"{where}.connect: unknown agent {peer!r}")
    for aid, parent in parents.items():
        if parent in kind_of and kind_of[parent] not in HOLDERS:
            errs.append(
                f"agents.{aid}.parent: {parent!r} is a {kind_of[parent]}; "
                "only the leader or a sub-lead holds children (or a coordinator)"
            )
    loop = _cycle({k: [v] for k, v in parents.items()})
    if loop:
        errs.append(f"agents: parent cycle {' -> '.join(loop)}")
    else:
        for aid in parents:
            # A top-level agent is its tree's root (depth 0), as the leader is.
            depth, node = 0, aid
            while node in parents and parents[node] != TOP:
                node, depth = parents[node], depth + 1
            if depth > MAX_DEPTH:
                errs.append(
                    f"agents.{aid}: depth {depth} exceeds spawn.max_depth "
                    f"{MAX_DEPTH}"
                )

    refs = _list(doc, "references")
    ref_ids = _ids(errs, refs, "id", "references", _KEY)
    for r in refs:
        if isinstance(r, dict):
            kind = r.get("kind")
            if kind not in REF_KINDS:
                errs.append(f"references.{r.get('id')}.kind: one of "
                            f"{', '.join(REF_KINDS)}")
            elif not r.get(kind):
                errs.append(f"references.{r.get('id')}: {kind}: is required")

    contracts = _list(doc, "contracts")
    contract_ids = _ids(errs, contracts, "id", "contracts", _KEY)
    for c in contracts:
        if not isinstance(c, dict):
            continue
        where = f"contracts.{c.get('id')}"
        if c.get("kind") not in CONTRACT_KINDS:
            errs.append(f"{where}.kind: one of {', '.join(CONTRACT_KINDS)}")
        if not str(c.get("text") or "").strip():
            errs.append(f"{where}.text: required")
        for p in c.get("parties") or []:
            if p not in known_agents:
                errs.append(f"{where}.parties: unknown agent {p!r}")
        for r in c.get("refs") or []:
            if r not in ref_ids:
                errs.append(f"{where}.refs: unknown reference {r!r}")

    issues = _list(doc, "issues")
    keys = _ids(errs, issues, "key", "issues", _KEY)
    types: Dict[str, str] = {}
    blocks: Dict[str, List[str]] = {}
    for it in issues:
        if not isinstance(it, dict):
            continue
        key = str(it.get("key") or "")
        where = f"issues.{key}"
        _unknown(errs, where, it, _ISSUE)
        typ = it.get("type", "task")
        types[key] = typ
        if typ not in ISSUE_TYPES:
            errs.append(f"{where}.type: one of {', '.join(ISSUE_TYPES)}")
        if not str(it.get("title") or "").strip():
            errs.append(f"{where}.title: required")
        bead = it.get("beads")
        if bead is not None:
            # One id, not a list: a spec key stands for one board issue, and
            # a list would leave the importer guessing which one it adopts.
            if not isinstance(bead, str):
                errs.append(f"{where}.beads: one beads id (a string), not "
                            f"{type(bead).__name__}")
            elif not _BEAD_ID.match(bead):
                errs.append(f"{where}.beads: not a beads id: {bead!r}")
        fp = it.get("fingerprint")
        if fp is not None and not str(fp).strip():
            errs.append(f"{where}.fingerprint: empty — leave it out or give "
                        "the scope's fingerprint")
        if fp is not None and it.get("beads"):
            errs.append(f"{where}.fingerprint: an adopted issue (beads:) is "
                        "its owner's; the import records no fingerprint on it")
        todos = it.get("todos")
        if todos is not None and not (
            isinstance(todos, list) and all(isinstance(t, str) for t in todos)
        ):
            errs.append(f"{where}.todos: must be a list of strings")
        prio = it.get("priority", 2)
        if not isinstance(prio, int) or not 0 <= prio <= 4:
            errs.append(f"{where}.priority: integer 0-4")
        blocks[key] = [str(b) for b in it.get("blocked_by") or []]
        for b in blocks[key]:
            if b not in keys:
                errs.append(f"{where}.blocked_by: unknown issue {b!r}")
        assignee = it.get("assignee")
        if assignee not in (None, "", "human") and assignee not in known_agents:
            errs.append(f"{where}.assignee: unknown agent {assignee!r}")
        if typ == "doc" and assignee not in (None, ""):
            errs.append(f"{where}.assignee: a doc is not assigned")
        if (typ == "epic" and assignee not in (None, "")
                and kind_of.get(assignee) not in ("sub-lead", "coordinator")):
            errs.append(f"{where}.assignee: an epic is held only by a "
                        "sub-lead (its stack collects the children) or a "
                        "coordinator (it hands the children out)")
        review = it.get("review")
        if review is not None:
            if review not in agent_ids:
                errs.append(f"{where}.review: unknown agent {review!r}")
            elif kind_of.get(review) != "reviewer":
                errs.append(f"{where}.review: {review!r} is not a reviewer")
        for r in it.get("refs") or []:
            if r not in ref_ids:
                errs.append(f"{where}.refs: unknown reference {r!r}")
        for c in it.get("contracts") or []:
            if c not in contract_ids:
                errs.append(f"{where}.contracts: unknown contract {c!r}")
        wc = it.get("contract")
        if wc is not None:
            _unknown(errs, f"{where}.contract", wc, set(WORK_CONTRACT_KEYS))
    for it in issues:
        if isinstance(it, dict) and it.get("parent") is not None:
            parent = str(it["parent"])
            if types.get(parent) != "epic":
                errs.append(f"issues.{it.get('key')}.parent: {parent!r} is "
                            "not an epic in this spec")
    loop = _cycle({str(it.get("key")): [str(it["parent"])] for it in issues
                   if isinstance(it, dict) and it.get("parent") is not None})
    if loop:
        errs.append(f"issues: parent cycle {' -> '.join(loop)}")
    loop = _cycle(blocks)
    if loop:
        errs.append(f"issues: blocked_by cycle {' -> '.join(loop)}")

    for i, d in enumerate(_list(doc, "decisions")):
        if not isinstance(d, dict) or not d.get("key") or not d.get("question"):
            errs.append(f"decisions[{i}]: key and question are required")
            continue
        for g in d.get("gates") or []:
            if g not in keys:
                errs.append(f"decisions.{d['key']}.gates: unknown issue {g!r}")

    planner = doc.get("planner")
    if planner is not None:
        errs.extend(_planner_errors(planner))
        errs.extend(_milestone_errors(doc, issues))
    return errs


def resolve_leader(doc: dict, choice: str = "") -> dict:
    """The import-time leader decision: ``own`` or ``shared:<session>``.

    On ``mesh.mode: attach`` the answer is always ``existing``: the mesh's
    current leader, optionally asserted by ``shared:<session>``.

    ``choice`` is what the person importing said; empty falls back to the
    spec's ``leader.mode``. ``ask`` with no choice refuses — the decision is
    the importer's to make, and guessing it would either start a second
    integrator on the same master or put one more mesh on someone's leader.
    """
    leader = doc.get("leader") or {}
    raw = (choice or leader.get("mode") or "ask").strip()
    if raw == "none":
        # No leader managed by this import: nothing is spawned, joined or
        # checked for it. Agents then hang from a top-level agent.
        return {"mode": "none"}
    if (doc.get("mesh") or {}).get("mode") == "attach":
        # An existing mesh already has its leader, and joining anyone else
        # as leader is refused by the mesh's exclusive check — so on attach
        # the leader is not a choice. A named session is an assertion the
        # executor checks against the mesh's live leader before anything is
        # spawned; no name adopts whoever leads it.
        if raw == "own":
            raise SpecError("own is impossible when attaching to a mesh")
        if raw not in ("ask", "shared") and not raw.startswith("shared:"):
            raise SpecError(f"unknown leader choice {raw!r}")
        return {"mode": "existing",
                "session": raw.partition(":")[2].strip() or None}
    if raw == "ask":
        raise SpecError(
            "this spec leaves the leader to the import: pass own or "
            "shared:<session>"
        )
    if raw == "own":
        if (doc.get("mesh") or {}).get("mode") == "attach":
            raise SpecError("own is impossible when attaching to a mesh")
        return {"mode": "own", **(leader.get("own") or {})}
    if raw == "shared" or raw.startswith("shared:"):
        shared = leader.get("shared") or {}
        session = raw.partition(":")[2].strip()
        candidates = [str(c) for c in shared.get("candidates") or []]
        if not session:
            if len(candidates) != 1:
                raise SpecError(
                    "shared needs a session: shared:<session> "
                    f"(candidates: {', '.join(candidates) or 'none listed'})"
                )
            session = candidates[0]
        if candidates and session not in candidates:
            raise SpecError(
                f"{session!r} is not among leader.shared.candidates "
                f"({', '.join(candidates)})"
            )
        return {"mode": "shared", "session": session,
                "handle": shared.get("handle") or "leader"}
    raise SpecError(f"unknown leader choice {raw!r}")


#: The smallest spec worth starting from: one sub-lead holding an epic, two
#: workers under it, a reviewer, a contract and a decision. ``validate`` passes
#: it (tests/test_workspec.py); the 명세 import modal inserts it and the
#: ``work-spec`` skill quotes it.
TEMPLATE = """\
spec: 1
name: my-feature                 # slug: mesh spec-<name>, refs spec:<name>:<key>
title: one line saying what the whole job delivers
workspace: my-workspace          # registered workspace: board and session cwd

mesh:
  mode: new                      # new | attach (attach needs name:)

leader:
  mode: ask                      # ask | own | shared -- the importer decides
  shared:
    candidates: []               # sessions allowed to lead; [] = any

agents:
  - id: lead-api                 # a sub-lead collects its children on a stack
    kind: sub-lead
  - id: api-1
    kind: worker
    parent: lead-api
  - id: api-2
    kind: worker
    parent: lead-api
  - id: rev
    kind: reviewer

contracts:
  - id: api-shape
    kind: interface              # seam | event | store | interface | policy
    title: request/response shape
    text: |
      The handler returns {ok, data}; errors carry {ok: false, error}.
    parties: [api-1, api-2]

issues:
  - key: api
    type: epic
    title: the API slice
    assignee: lead-api           # an epic is held only by a sub-lead
  - key: handler
    title: add the handler
    parent: api
    assignee: api-1
    review: rev
    goal: what is true when this is done
    done_when: the handler test passes
    contracts: [api-shape]
  - key: client
    title: call the handler from the client
    parent: api
    assignee: api-2
    blocked_by: [handler]

decisions:
  - key: auth
    question: does the handler need auth?
    options: [none, token]
    recommended: token
    gates: [client]
"""


def _compose(text: str):
    """The YAML node tree of ``text``, or None when it does not parse."""
    try:
        return yaml.compose(text)
    except yaml.YAMLError:
        return None


def _get(node, key: str):
    """The value node under ``key`` of a mapping node, and its key node."""
    if isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value == key:
                return k, v
    return None, None


_ID_KEY = {"agents": "id", "references": "id", "contracts": "id",
           "issues": "key", "decisions": "key"}
_STEP = re.compile(r"\[(\d+)\]")


def locate(text: str, errors: List[str]) -> List[Optional[int]]:
    """The 1-based YAML line each of ``errors`` is about (None: unknown).

    An error line starts with its path, the way :func:`validate` writes it:
    ``agents[1].kind``, ``issues.W2.blocked_by`` (an item named by its id or
    key), ``subroles.shader``. The path is walked down the YAML node tree as
    far as it goes, and the deepest node reached gives the line — a path
    that names a missing key stops at its parent, which is where the key
    belongs. ``unknown key(s)`` points at the first unknown key itself.
    """
    root = _compose(text)
    out: List[Optional[int]] = []
    for err in errors:
        found = re.search(r"\bline (\d+)", err)
        if root is None or err.startswith("not valid YAML"):
            out.append(int(found.group(1)) if found else None)
            continue
        out.append(_locate_one(root, err))
    return out


def _locate_one(root, err: str) -> Optional[int]:
    path, _, message = err.partition(": ")
    path = path.strip()
    node, block = root, ""
    if path != "spec" or "unknown key" not in message:
        parts = [p for p in _STEP.sub(r".[\1]", path).split(".") if p]
        i = 0
        while i < len(parts):
            part = parts[i]
            if isinstance(node, yaml.SequenceNode):
                index = _STEP.fullmatch(part)
                nxt = None
                if index:
                    k = int(index.group(1))
                    nxt = node.value[k] if k < len(node.value) else None
                    i += 1
                else:
                    # An id may itself hold dots (``_KEY`` allows them):
                    # take the longest run of parts that names an item.
                    for j in range(len(parts), i, -1):
                        name = ".".join(parts[i:j])
                        for item in node.value:
                            _, v = _get(item, _ID_KEY.get(block, "id"))
                            if isinstance(v, yaml.ScalarNode) and v.value == name:
                                nxt = item
                                break
                        if nxt is not None:
                            i = j
                            break
                if nxt is None:
                    break
                node = nxt
                continue
            _, value = _get(node, part)
            if value is None:
                break
            if node is root:
                block = part
            node = value
            i += 1
    unknown = re.search(r"unknown key\(s\) (.+)$", message)
    if unknown and isinstance(node, yaml.MappingNode):
        names = {n.strip() for n in unknown.group(1).split(",")}
        for k, _ in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value in names:
                return k.start_mark.line + 1
    return node.start_mark.line + 1


def preview(doc: dict) -> dict:
    """The sessions and the work a valid ``doc`` describes, before any
    leader is chosen: what the import would start, and in what order the
    work can begin.

    ``sessions`` is the agent tree depth-first under the leader, each with
    the queue :func:`plan` gives it (priority order; the first is the spawn's
    issue). ``tasks`` is every issue with the wave it can start in: 0 when
    nothing blocks it, else one past its latest ``blocked_by`` — and the
    decisions that gate it, which hold it whatever its wave.
    """
    leader = doc.get("leader") or {}
    agents = _list(doc, "agents")
    issues = _list(doc, "issues")
    owned: Dict[str, List[dict]] = {}
    reviews: Dict[str, List[str]] = {}
    for it in issues:
        if it.get("assignee") not in (None, "", "human"):
            owned.setdefault(it["assignee"], []).append(it)
        if it.get("review"):
            reviews.setdefault(it["review"], []).append(it["key"])
    children: Dict[str, List[dict]] = {}
    for a in agents:
        children.setdefault(a.get("parent") or LEADER_ID, []).append(a)

    own = leader.get("own") or {}
    sessions: List[dict] = []
    if leader.get("mode") != "none":
        sessions.append({
            "id": LEADER_ID, "kind": "leader", "depth": 0, "parent": None,
            "role": "leader", "subroles": [],
            "workflow": own.get("workflow") or "improv-leader",
            "mode": "existing" if (doc.get("mesh") or {}).get("mode") == "attach"
            else leader.get("mode", "ask"),
            "queue": [], "reviews": [], "connect": [],
        })

    def walk(parent: str, depth: int) -> None:
        for a in children.get(parent, []):
            kind = a.get("kind", "worker")
            queue = sorted(owned.get(a["id"], []),
                           key=lambda i: i.get("priority", 2))
            sessions.append({
                "id": a["id"], "kind": kind, "depth": depth,
                "parent": None if parent == TOP else parent,
                "handle": a.get("handle") or a["id"],
                "role": a.get("role") or KINDS[kind][0],
                "subroles": list(a.get("subroles") or []),
                "workflow": a.get("workflow") or KINDS[kind][1],
                "profile": a.get("profile") or "",
                "inputs": dict(a.get("inputs") or {}),
                "start_issue": "" if queue else (a.get("start_issue") or "none"),
                "queue": [i["key"] for i in queue],
                "reviews": reviews.get(a["id"], []),
                "connect": list(a.get("connect") or []),
            })
            walk(a["id"], depth + 1)

    walk(TOP, 0)
    walk(LEADER_ID, 1)

    gates: Dict[str, List[str]] = {}
    for d in _list(doc, "decisions"):
        for g in d.get("gates") or []:
            gates.setdefault(g, []).append(d["key"])
    blocked = {it["key"]: list(it.get("blocked_by") or []) for it in issues}
    wave: Dict[str, int] = {}

    def wave_of(key: str) -> int:
        if key not in wave:
            wave[key] = 1 + max((wave_of(b) for b in blocked[key]), default=-1)
        return wave[key]

    tasks = [{
        "key": it["key"], "type": it.get("type", "task"),
        "title": it.get("title") or "", "priority": it.get("priority", 2),
        "parent": it.get("parent"), "blocked_by": blocked[it["key"]],
        "assignee": it.get("assignee") or "", "review": it.get("review") or "",
        "size": it.get("size") or "", "wave": wave_of(it["key"]),
        "gated_by": gates.get(it["key"], []),
    } for it in issues]
    return {
        "sessions": sessions,
        "tasks": tasks,
        "contracts": [{"id": c["id"], "kind": c.get("kind"),
                       "title": c.get("title") or "",
                       "parties": list(c.get("parties") or [])}
                      for c in _list(doc, "contracts")],
        "decisions": [{"key": d["key"], "question": d.get("question") or "",
                       "recommended": d.get("recommended") or "",
                       "gates": list(d.get("gates") or [])}
                      for d in _list(doc, "decisions")],
    }


def mesh_name(doc: dict) -> str:
    return (doc.get("mesh") or {}).get("name") or f"spec-{doc['name']}"


def _agent_order(agents: List[dict]) -> List[dict]:
    """Agents parents-first, so every spawn names a parent that exists."""
    placed = {LEADER_ID, TOP}
    out: List[dict] = []
    pending = list(agents)
    while pending:
        rest = []
        for a in pending:
            if (a.get("parent") or LEADER_ID) in placed:
                out.append(a)
                placed.add(a["id"])
            else:
                rest.append(a)
        if len(rest) == len(pending):  # validate() reports the cycle
            break
        pending = rest
    return out


def _issue_order(issues: List[dict]) -> List[dict]:
    """Epics first, each after the epic it hangs under, then the rest in
    spec order — so every issue's ``parent`` is created before it is.

    A stable sort on "is an epic" was enough while an epic's parent could
    only come first by luck of the spec's order; an epic listed before its
    parent epic was then created with no parent at all, and the importer
    said nothing (claunch-workspec-ready-dispatcher-uegb4.1)."""
    epics = [i for i in issues if i.get("type") == "epic"]
    keys = {str(i.get("key")) for i in epics}
    out: List[dict] = []
    placed: set = set()
    pending = epics
    while pending:
        rest = []
        for it in pending:
            parent = it.get("parent")
            if parent is None or parent in placed or parent not in keys:
                out.append(it)
                placed.add(str(it.get("key")))
            else:
                rest.append(it)
        if len(rest) == len(pending):  # a parent cycle: validate() stops it
            out.extend(rest)
            break
        pending = rest
    return out + [i for i in issues if i.get("type") != "epic"]


def spec_edges(doc: dict) -> List[tuple]:
    """Every ``blocked_by`` line of the spec as ``(issue key, blocked_by
    key)``, in file order -- what ``--drop-edge`` may name. Read off the
    document as written, so it answers for a spec :func:`validate` refuses
    (a cycle inside the spec is a reason to drop an edge)."""
    out: List[tuple] = []
    for it in _list(doc, "issues"):
        if not isinstance(it, dict):
            continue
        for b in it.get("blocked_by") or []:
            out.append((str(it.get("key")), str(b)))
    return out


def parse_drop_edge(doc: dict, text: str) -> tuple:
    """``<from>:<to>`` as one of the spec's edges (:func:`spec_edges`).

    A key may itself hold ``:`` (``_KEY``; a contract issue is
    ``contract:<id>``), so every split point is tried and the one that names
    an edge of the spec wins. No split naming an edge, or more than one, is a
    :class:`SpecError` -- the import never guesses which edge was meant
    (claunch-8ue0a)."""
    edges = set(spec_edges(doc))
    parts = text.split(":")
    hits = []
    for i in range(1, len(parts)):
        pair = (":".join(parts[:i]), ":".join(parts[i:]))
        if pair in edges:
            hits.append(pair)
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise SpecError(
            f"--drop-edge {text}: the spec has no such edge — give "
            "<issue key>:<blocked_by key> of a blocked_by line in the spec")
    raise SpecError(
        f"--drop-edge {text}: names more than one edge of the spec ("
        + ", ".join(f"{a} blocked_by {b}" for a, b in hits) + ")")


def drop_edges(doc: dict, texts) -> tuple:
    """``(doc', dropped)``: a copy of ``doc`` without the ``blocked_by``
    lines ``texts`` (``--drop-edge`` values) name, and those edges as
    ``(issue key, blocked_by key)`` in the order given, each once.

    Only a person's ``--drop-edge`` removes an edge: nothing here decides to
    leave one out (claunch-8ue0a). Every value must name an edge of the spec
    (:func:`parse_drop_edge`); one that does not refuses them all."""
    dropped: List[tuple] = []
    errs: List[str] = []
    for text in texts or ():
        try:
            pair = parse_drop_edge(doc, str(text))
        except SpecError as exc:
            errs.append(str(exc))
            continue
        if pair not in dropped:
            dropped.append(pair)
    if errs:
        raise SpecError("\n".join(errs))
    if not dropped:
        return doc, []
    gone = set(dropped)
    out = dict(doc)
    issues = []
    for it in _list(doc, "issues"):
        if isinstance(it, dict) and it.get("blocked_by"):
            key = str(it.get("key"))
            keep = [b for b in it["blocked_by"] if (key, str(b)) not in gone]
            if len(keep) != len(it["blocked_by"]):
                it = {**it, "blocked_by": keep}
        issues.append(it)
    out["issues"] = issues
    return out, dropped


def plan(doc: dict, leader_choice: str = "") -> List[dict]:
    """The ordered actions an import performs. Raises if ``doc`` is invalid.

    Order matters: the board first (issues exist before anyone is pointed at
    them, so a spawn's ``--issue`` takes instead of minting), then the mesh
    and its vocabulary, then the leader, then agents parents-first.
    """
    errs = validate(doc)
    if errs:
        raise SpecError("invalid spec:\n- " + "\n- ".join(errs))
    lead = resolve_leader(doc, leader_choice)
    if lead["mode"] == "none":
        under = sorted(a["id"] for a in _list(doc, "agents")
                       if (a.get("parent") or LEADER_ID) == LEADER_ID)
        if under:
            raise SpecError(
                "no leader was chosen, but these agents hang under it: "
                + ", ".join(under))
    name = doc["name"]
    mesh = mesh_name(doc)
    tag = f"spec:{name}"
    acts: List[dict] = []
    if lead["mode"] == "existing":
        # First of all: a failed check must leave the board untouched.
        acts.append({"do": "leader-check", "agent": LEADER_ID, "mesh": mesh,
                     "session": lead["session"]})

    for r in _list(doc, "references"):
        acts.append({"do": "reference", "id": r["id"], "kind": r["kind"]})
    for c in _list(doc, "contracts"):
        acts.append({"do": "issue", "key": f"contract:{c['id']}", "type": "doc",
                     "external_ref": f"{tag}:contract:{c['id']}"})
    issues = _list(doc, "issues")
    for it in _issue_order(issues):
        if it.get("beads"):
            # An issue the spec adopts: one `beads: <id>` tag says "this
            # already exists on the board", so the plan carries the id and
            # none of the creation fields — an executor that read
            # `external_ref` off this action would stamp a ref onto an issue
            # whose owner minted its own (claunch-e6iew §5; br keeps refs
            # unique per issue, claunch-7r1qr.1).
            acts.append({"do": "issue", "key": it["key"],
                         "type": it.get("type", "task"),
                         "beads": str(it["beads"]),
                         "parent": it.get("parent")})
            continue
        acts.append({
            "do": "issue", "key": it["key"], "type": it.get("type", "task"),
            "priority": it.get("priority", 2), "parent": it.get("parent"),
            "external_ref": f"{tag}:{it['key']}",
            "labels": [tag, *(it.get("labels") or []),
                       *(["human"] if it.get("assignee") == "human" else [])],
            **({"fingerprint": str(it["fingerprint"])}
               if it.get("fingerprint") is not None else {}),
        })
    for it in issues:
        if it.get("beads"):
            # Deps on an adopted issue are its owner's, like everything else
            # about it: the import writes the assignee and stops.
            continue
        for b in it.get("blocked_by") or []:
            acts.append({"do": "dep", "issue": it["key"], "blocked_by": b})
    for d in _list(doc, "decisions"):
        for g in d.get("gates") or []:
            acts.append({"do": "comment", "issue": g,
                         "text": f"BLOCKED: decision {d['key']}"})

    if (doc.get("mesh") or {}).get("mode", "new") == "new":
        acts.append({"do": "mesh-create", "mesh": mesh})
    if doc.get("roles") or doc.get("subroles"):
        acts.append({"do": "mesh-roles", "mesh": mesh,
                     "subroles": sorted(doc.get("subroles") or {})})

    if lead["mode"] == "own":
        acts.append({"do": "spawn", "agent": LEADER_ID, "role": "leader",
                     "mesh": mesh, "workflow": lead.get("workflow") or
                     "improv-leader", "parent": None})
    elif lead["mode"] == "shared":
        acts.append({"do": "mesh-join", "agent": LEADER_ID,
                     "session": lead["session"], "mesh": mesh,
                     "handle": lead["handle"], "role": "leader"})

    owned: Dict[str, List[dict]] = {}
    for it in issues:
        if it.get("assignee") not in (None, "", "human"):
            owned.setdefault(it["assignee"], []).append(it)
    for a in _agent_order(_list(doc, "agents")):
        kind = a.get("kind", "worker")
        queue = sorted(owned.get(a["id"], []),
                       key=lambda i: i.get("priority", 2))
        parent = a.get("parent") or LEADER_ID
        act = {
            "do": "spawn", "agent": a["id"], "kind": kind, "mesh": mesh,
            # None: a top-level session, created with a profile.
            "parent": None if parent == TOP else parent,
            "role": a.get("role") or KINDS[kind][0],
            "subroles": list(a.get("subroles") or []),
            "workflow": a.get("workflow") or KINDS[kind][1],
            "issue": queue[0]["key"] if queue else None,
        }
        if not queue and a.get("start_issue") == "pending":
            act["start_issue"] = "pending"
        if a.get("inputs"):
            act["inputs"] = dict(a["inputs"])
        acts.append(act)
        for it in queue[1:]:
            acts.append({"do": "assign", "issue": it["key"], "agent": a["id"]})
        if kind == "sub-lead":
            acts.append({"do": "stack", "agent": a["id"]})
    for a in _list(doc, "agents"):
        for peer in a.get("connect") or []:
            acts.append({"do": "connect", "mesh": mesh, "a": a["id"],
                         "b": peer})
    return acts
