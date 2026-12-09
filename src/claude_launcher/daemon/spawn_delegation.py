"""Spawn delegations: the children a person's Fleet launch lets a session
make, and end, without a card each (claunch-rlta1).

A fleet preset may declare a child group ``spawn: lazy`` instead of a
``count`` (:mod:`claude_launcher.fleet`). The launch then starts only the
group's parent -- the milestone preset's scheduler -- and the person's
approval of that launch carries a delegation with it: *this session may make
up to ``max`` children of this workflow, on the profile and model the person
picked, and end the ones that hold no work*. The user's decision (th-cfea91
m-caaef486, option b): a spawn inside it is created at once, no card; a spawn
outside it goes through the spawn gate as before.

Every launch with a lazy group writes one row per group to
``<launcher home>/fleet/delegations.json``::

    {id, launch, holder, workflow, root_workflow, group, label, max, handle,
     mesh, role, workspace, worktree, profile, model, by, by_actor, at,
     created: [<session>...], revoked: "" | <why>, revoked_at}

The two checks the daemon makes against a row:

* :func:`match` -- an agent's child spawn (``api.h_session_spawn``, before the
  spawn gate). The body may carry only :data:`ALLOWED` fields: everything a
  child is placed by (workspace, worktree, role, mesh, profile, model) comes
  from the row, the values the launch would have given the member it no
  longer starts (s1433 review (1)). Anything else -- ``root``, ``fork``,
  ``connect``, ``prompt_packs`` ... -- sends the request to the card.
* :func:`reapable` -- an agent's kill (``api._gated_kill``, before the kill
  gate). Only a session this holder made under the row, and only while it
  holds no open board issue -- neither an active one nor an open scope it is
  the assignee of (a worker parked on a decision-wait scope is not reaped,
  s1433 review (3)).

A row is revoked (:func:`revoke`) when its holder session is gone or the
holder's root run of ``root_workflow`` has ended (done/aborted -- s1433
review (2)); :func:`match` revokes on the spot when it finds either, so a
holder that outlives its run grows nothing.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .. import atomic

FILE = "delegations.json"
_LOCK = threading.Lock()

#: The body fields a delegated spawn may carry (s1433 review (1)). ``beads``
#: only as ``existing-pending`` (the MCP ``issue_pending``, renamed before it
#: reaches the daemon) -- the member starts with no issue and takes the scope
#: its holder assigns.
ALLOWED = ("workflow", "cflow_inputs", "name", "task", "beads", "issue_pending")
PENDING_ISSUE = "existing-pending"
#: Run statuses that end a delegation.
ENDED = ("done", "aborted")


def path() -> Path:
    from .. import config
    return config.launcher_home() / "fleet" / FILE


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _read() -> List[dict]:
    p = path()
    if not p.is_file():
        return []
    try:
        doc = json.loads(atomic.read_text(p) or "[]")
    except (OSError, ValueError):
        return []
    return [r for r in doc if isinstance(r, dict)] if isinstance(doc, list) else []


def _write(rows: List[dict]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with atomic.scratch(p) as tmp:
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        atomic.replace(tmp, p)


def rows() -> List[dict]:
    with _LOCK:
        return _read()


def get(rid: str) -> Optional[dict]:
    return next((r for r in rows() if r.get("id") == rid), None)


def of_holder(holder: str, *, live_only: bool = True) -> List[dict]:
    return [r for r in rows() if r.get("holder") == holder
            and not (live_only and r.get("revoked"))]


def of_launch(launch: str) -> List[dict]:
    return [r for r in rows() if r.get("launch") == launch]


def record(*, launch: str, holder: str, group: dict, by: str,
           by_actor: Optional[dict] = None) -> dict:
    """Write one delegation for ``group`` (a row of ``fleet.expand``'s
    ``delegations``) held by session ``holder``; answers the row."""
    row = {"id": "dl-" + uuid.uuid4().hex[:10], "launch": launch, "holder": holder,
           "workflow": str(group.get("workflow") or ""),
           "root_workflow": str(group.get("root_workflow") or ""),
           "group": str(group.get("group") or ""), "label": str(group.get("label") or ""),
           "max": int(group.get("max") or 0), "handle": str(group.get("handle") or ""),
           "mesh": str(group.get("mesh") or ""), "role": str(group.get("role") or "worker"),
           "workspace": str(group.get("workspace") or ""),
           "worktree": str(group.get("worktree") or ""),
           "profile": str(group.get("profile") or ""), "model": str(group.get("model") or ""),
           # The packs the launch's node named (claunch-po8mi). A row written
           # before the key existed has none, and is not filled in later.
           "prompt_packs": [str(p) for p in group.get("prompt_packs") or []],
           "by": by, "by_actor": dict(by_actor or {}), "at": _now(),
           "created": [], "revoked": "", "revoked_at": ""}
    with _LOCK:
        all_rows = _read()
        all_rows.append(row)
        _write(all_rows)
    return row


def _update(rid: str, change: Callable[[dict], None]) -> Optional[dict]:
    with _LOCK:
        all_rows = _read()
        row = next((r for r in all_rows if r.get("id") == rid), None)
        if row is None:
            return None
        change(row)
        _write(all_rows)
        return dict(row)


def add_created(rid: str, session: str) -> Optional[dict]:
    def change(row: dict) -> None:
        if session not in row.setdefault("created", []):
            row["created"].append(session)
    return _update(rid, change)


def set_max(rid: str, value: int, *, by: str) -> Optional[dict]:
    """Raise (or lower) row ``rid``'s cap to ``value``: a person's press on the
    Fleet screen when the concurrency they set is over the cap (the user's
    decision D1, th-cfea91 m-5cbb8540). The caller checks ``value`` against
    the preset param's ``max``; each change is kept in ``max_changes``."""
    def change(row: dict) -> None:
        was = int(row.get("max") or 0)
        if was != int(value):
            row["max"] = int(value)
            row.setdefault("max_changes", []).append(
                {"from": was, "to": int(value), "by": by, "at": _now()})
    return _update(rid, change)


def revoke(rid: str, why: str) -> Optional[dict]:
    def change(row: dict) -> None:
        if not row.get("revoked"):
            row["revoked"] = why or "revoked"
            row["revoked_at"] = _now()
    return _update(rid, change)


def revoke_holder(holder: str, why: str) -> List[dict]:
    """Revoke every live row ``holder`` holds (its session ended)."""
    return [r for r in (revoke(row["id"], why) for row in of_holder(holder)) if r]


# --------------------------------------------------------------------------- #
# the checks
# --------------------------------------------------------------------------- #

#: ``alive(session) -> bool``: the session exists and has not exited.
Alive = Callable[[str], bool]
#: ``run_state(holder, workflow) -> "running" | "ended" | ""``: whether the
#: holder has a live run of ``workflow`` (``""``: none found yet -- a launch
#: whose run has not started, which matches nothing but revokes nothing).
RunState = Callable[[str, str], str]


def live_created(row: dict, alive: Alive) -> List[str]:
    return [s for s in row.get("created") or [] if alive(s)]


def body_refusal(body: dict) -> str:
    """Why ``body`` is outside every delegation by its fields alone; ``""``
    when it carries only :data:`ALLOWED` ones."""
    extra = sorted(k for k in body if k not in ALLOWED and body.get(k) not in (None, "", [], {}))
    if extra:
        return "fields outside the delegation: " + ", ".join(extra)
    beads = body.get("beads")
    if beads not in (None, "", PENDING_ISSUE):
        return f"beads {beads!r}: a delegated member starts with no issue ({PENDING_ISSUE})"
    if body.get("cflow_inputs") is not None and not isinstance(body["cflow_inputs"], dict):
        return "cflow_inputs: must be a mapping"
    return ""


def match(holder: str, body: dict, *, alive: Alive,
          run_state: RunState) -> Tuple[Optional[dict], str]:
    """The live delegation ``holder``'s spawn ``body`` falls inside, or
    ``(None, why)``. A row whose holder has gone or whose root run ended is
    revoked here."""
    mine = of_holder(holder)
    if not mine:
        return None, "no delegation"
    if not alive(holder):
        revoke_holder(holder, "holder session ended")
        return None, "holder session ended"
    workflow = str(body.get("workflow") or "")
    why = body_refusal(body)
    if why:
        return None, why
    candidates = [r for r in mine if r.get("workflow") == workflow]
    if not candidates:
        return None, (f"workflow {workflow or '(none)'!r} is not delegated "
                      f"(delegated: {', '.join(sorted({r['workflow'] for r in mine}))})")
    last = ""
    for row in candidates:
        state = run_state(holder, row.get("root_workflow") or "") if row.get("root_workflow") else "running"
        if state == "ended":
            revoke(row["id"], f"root run of {row['root_workflow']} ended")
            last = f"root run of {row['root_workflow']} ended"
            continue
        if state != "running":
            last = f"no live run of {row['root_workflow']} yet"
            continue
        n = len(live_created(row, alive))
        if n >= int(row.get("max") or 0):
            last = f"{n} live of at most {row.get('max')} delegated {row.get('group')} members"
            continue
        return row, ""
    return None, last or "no delegation matches"


def member_name(row: dict, alive: Alive, taken: Callable[[str], bool]) -> str:
    """A session name for the next member: ``<mesh>-<handle with n>``, the
    first ``n`` whose name is not taken (exited records included -- the
    manager refuses a used name)."""
    template = row.get("handle") or (row.get("group", "w") + "{n}")
    base = f"{row['mesh']}-" if row.get("mesh") else ""
    for n in range(1, 1000):
        name = base + template.replace("{n}", str(n)).replace("{id}", row.get("group") or "")
        if not taken(name):
            return name
    raise ValueError("no free member name")


def worktree_template(spec_name: str, keeps_board: bool) -> str:
    """The worktree a member is placed in: the import's own rule for a spec
    agent (``spec-<spec>-<handle>``, ``workspec_import._spawn_body``), or
    none when an automatic worktree would leave the workspace's board
    (``workspec_import.worktree_keeps_board``)."""
    return f"spec-{spec_name}-{{handle}}" if keeps_board else ""


def handle_of(row: dict, name: str) -> str:
    """A member's handle: its session name without the ``<mesh>-`` prefix."""
    prefix = f"{row['mesh']}-" if row.get("mesh") else ""
    return name[len(prefix):] if prefix and name.startswith(prefix) else name


def child_body(row: dict, body: dict, *, name: str) -> dict:
    """The children-route body a delegated spawn creates: the agent's
    allowed fields, everything else from the row."""
    out = {k: body[k] for k in ("workflow", "cflow_inputs", "task") if body.get(k) not in (None, "")}
    out["name"] = name
    out["workflow"] = row["workflow"]
    out["beads"] = PENDING_ISSUE
    if row.get("mesh"):
        out["mesh"] = row["mesh"]
        out["role"] = row.get("role") or "worker"
    if row.get("workspace"):
        out["workspace"] = row["workspace"]
    if row.get("worktree"):
        out["worktree"] = row["worktree"].replace("{handle}", handle_of(row, name))
    for key in ("profile", "model"):
        if row.get(key):
            out[key] = row[key]
    if row.get("prompt_packs"):
        # From the row the person approved, never from the agent's body
        # (``prompt_packs`` is not in ALLOWED: asked for, it goes to the card).
        out["prompt_packs"] = list(row["prompt_packs"])
    if not out.get("task"):
        out["task"] = (f"{row.get('label') or row.get('group')} — {row['holder']} 가 Fleet 위임"
                       f"({row['id']})으로 만든 {row['workflow']} 세션이다. 일은 부모가 배정한다.")
    return out


def reapable(asker: str, target: str, *, holds_open: Callable[[str], Optional[bool]]) -> Tuple[Optional[dict], str]:
    """The delegation under which ``asker`` may end ``target`` with no card,
    or ``(None, why)``. ``holds_open(target)``: True when the target is the
    assignee of an open board issue or holds an active one, False when it
    holds none, None when the board could not tell (then: the card)."""
    row = next((r for r in of_holder(asker) if target in (r.get("created") or [])), None)
    if row is None:
        return None, "not a member this session made under a delegation"
    held = holds_open(target)
    if held is None:
        return None, "the board could not tell whether it holds work"
    if held:
        return None, "it holds an open issue (a scope it is assigned, or active work)"
    return row, ""


__all__ = ["ALLOWED", "match", "reapable", "record", "revoke", "revoke_holder",
           "child_body", "member_name", "of_holder", "of_launch", "rows", "get",
           "add_created", "live_created", "body_refusal", "path"]

