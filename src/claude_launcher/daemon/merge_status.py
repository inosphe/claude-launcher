"""Merge status for the PR page's second tab (claunch-izik1).

Who merges on this daemon and where each stands: the sessions whose mesh role
is ``leader`` or ``merger``, and any session driving an ``improv-leader-v2``
run. For each such session the answer carries

* its v2 run -- status, the labels of the active nodes and a ``phase`` read
  off them (standby, integrating, paused, reflecting, ...);
* the run's landing queue (``collections.landing``), each row with the
  preview merge the leader measured for it (``refs/claunch/preview/<branch>``,
  written by ``tools/preview_land.py`` only when the measurement passed) and
  whether that preview still sits on the current ``master``;

and for each repository those sessions merge into, the delayed sweep queue:
the regression pause (the failed job, its SHA and first failing tests, the
repair issue), job counts by status and the jobs running, queued and lately
failed.

Everything is read from local files -- run state, the queue database, git
refs. No ``gh`` call is made, so the tab works without the forge.

The functions take their readers as arguments so the tests can feed them
fixtures; :func:`collect` wires the real ones.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any, Callable, Dict, Iterable, List, Optional

#: The workflow whose runs are listed whatever the session's mesh role.
LEADER_WORKFLOW = "improv-leader-v2"

#: Mesh roles (or subroles) that make a session a merger of this daemon.
MERGE_ROLES = ("leader", "merger")

#: Git namespace ``tools/preview_land.py`` leaves a green preview merge in.
PREVIEW_NS = "refs/claunch/preview/"

#: How many jobs of each kind the tab lists.
RECENT_FAILED = 5
ACTIVE_JOBS = 10

#: Active node label -> phase. The first matching label in this order wins,
#: so a run holding a wait inside the integrate branch reads as integrating.
PHASES = (
    ("merge-paused", "paused"),
    ("handle-regression", "repairing"),
    ("batch-failed", "integrating"),
    ("checkpoint-hold", "integrating"),
    ("checkpoint-repair", "integrating"),
    ("checkpoint-check", "integrating"),
    ("integrate", "integrating"),
    ("admission", "integrating"),
    ("integrate-preflight", "integrating"),
    ("ahead-push", "integrating"),
    ("ahead-approval", "integrating"),
    ("ahead-check", "integrating"),
    ("deployed-wait", "reflecting"),
    ("reflect-pregate", "reflecting"),
    ("reflect-closed", "reflecting"),
    ("reflect", "reflecting"),
    ("landed-notice", "notifying"),
    ("wind-down-decision", "winding-down"),
    ("wrapup", "winding-down"),
    ("intake", "intake"),
    ("standby", "standby"),
)


def phase_of(status: Optional[str], labels: Iterable[str]) -> str:
    """The run's phase from its status and active node labels. A run that is
    not running says its status (``done``, ``failed``, ``waiting_approval``
    reads through its node instead, since a gate sits on one)."""
    if status not in ("running", "waiting_approval"):
        return str(status or "none")
    short = {str(label).rsplit("/", 1)[-1] for label in labels}
    for label, phase in PHASES:
        if label in short:
            return phase
    return "other"


def is_merger(roles: Iterable[str]) -> bool:
    return any(str(r) in MERGE_ROLES for r in roles or ())


# --- the leader's run ---------------------------------------------------

def run_view(state: Dict[str, Any], label_of: Callable[[str], str]) -> Dict[str, Any]:
    """The part of a v2 run's state the tab shows. ``label_of(node_id)`` names
    an active node (its label, else id)."""
    inst = state.get("inst") or {}
    labels: List[str] = []
    for iid in state.get("active") or []:
        rec = inst.get(iid) or {}
        node = rec.get("node")
        if node:
            labels.append(label_of(node))
    windows = []
    for iid in state.get("active") or []:
        held = (inst.get(iid) or {}).get("held")
        if isinstance(held, dict) and held.get("opens_at"):
            windows.append({"option": held.get("option"), "opens_at": held.get("opens_at")})
    landing = ((state.get("collections") or {}).get("landing") or {}).get("items") or []
    return {
        "run": state.get("run_id"),
        "workflow": state.get("workflow"),
        "status": state.get("status"),
        "reason": state.get("reason"),
        "round": state.get("round"),
        "updated": state.get("updated"),
        "current": labels,
        "phase": phase_of(state.get("status"), labels),
        "windows": windows,
        "landing": [dict(item) for item in landing if isinstance(item, dict)],
    }


# --- previews -----------------------------------------------------------

def parse_previews(text: str) -> Dict[str, Dict[str, Any]]:
    """``git for-each-ref`` lines (``<ref> <sha> <unix time> <parents...>``) as
    ``{branch: {sha, at, parents}}``; the branch is the ref under
    :data:`PREVIEW_NS`."""
    out: Dict[str, Dict[str, Any]] = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].startswith(PREVIEW_NS):
            continue
        try:
            at = float(parts[2])
        except ValueError:
            at = None
        out[parts[0][len(PREVIEW_NS):]] = {"sha": parts[1], "at": at, "parents": parts[3:]}
    return out


def preview_for(item: Dict[str, Any], previews: Dict[str, Dict[str, Any]],
                master: Optional[str]) -> Optional[Dict[str, Any]]:
    """The preview of a landing row: found under its branch name (also as
    ``origin/<branch>``, the form a PR candidate is measured from). ``on_tip``
    says whether the preview merged the row's recorded tip; ``fresh`` whether
    its other parent is the current master (None when master is unknown)."""
    branch = str(item.get("branch") or "")
    if not branch:
        return None
    found = previews.get(branch) or previews.get(f"origin/{branch}")
    if found is None:
        return None
    parents = list(found.get("parents") or [])
    tip = str(item.get("tip") or "")
    return {
        "ref": PREVIEW_NS + (branch if branch in previews else f"origin/{branch}"),
        "sha": found.get("sha"),
        "at": found.get("at"),
        "on_tip": bool(tip) and tip in parents,
        "fresh": (master in parents) if master else None,
    }


# --- the sweep queue ----------------------------------------------------

def sweep_view(status: Dict[str, Any], pause: Dict[str, Any]) -> Dict[str, Any]:
    """The queue part of one repository: ``status`` is ``Queue.status(repo)``
    and ``pause`` is ``delayed_sweep_cli.pause_state`` for the same repo."""
    jobs = list(status.get("jobs") or [])
    counts: Dict[str, int] = {}
    for job in jobs:
        counts[job.get("status") or "?"] = counts.get(job.get("status") or "?", 0) + 1

    def brief(job: Dict[str, Any]) -> Dict[str, Any]:
        return {k: job.get(k) for k in ("id", "sha", "issue", "owner", "status", "created",
                                        "attempts", "remeasures", "covered_by")}

    active = [brief(j) for j in jobs if j.get("status") in ("running", "queued", "pending")]
    active.sort(key=lambda j: (j["status"] != "running", j.get("created") or 0))
    failed = [brief(j) for j in jobs if j.get("status") in ("failed", "stuck")]
    failed.sort(key=lambda j: -(j.get("created") or 0))
    return {"pause": pause, "counts": counts,
            "active": active[:ACTIVE_JOBS], "active_total": len(active),
            "failed": failed[:RECENT_FAILED]}


# --- wiring -------------------------------------------------------------

def _git(repo: str, *args: str) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                              timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def read_previews(repo: str) -> Dict[str, Dict[str, Any]]:
    out = _git(repo, "for-each-ref", PREVIEW_NS.rstrip("/"),
               "--format=%(refname) %(objectname) %(committerdate:unix) %(parent)")
    return parse_previews(out or "")


def read_master(repo: str) -> Optional[str]:
    out = _git(repo, "rev-parse", "--verify", "--quiet", "master^{commit}")
    return out.strip() if out else None


def leader_runs(cwd: str, session: str,
                scopes_cache: Optional[Dict[str, List[str]]] = None) -> List[Dict[str, Any]]:
    """The main-slot v2 runs of ``session`` in ``cwd`` (a side or nested run is
    not the session's merge state). ``scopes_cache`` keeps one directory
    listing per cwd across the calls of one :func:`collect` -- the main
    checkout holds hundreds of slots and most sessions stand in it."""
    from ..cflow2 import store as store2

    out: List[Dict[str, Any]] = []
    cache = scopes_cache if scopes_cache is not None else {}
    if cwd not in cache:
        try:
            cache[cwd] = store2.list_scopes(cwd)
        except (OSError, ValueError):
            cache[cwd] = []
    for scope in cache[cwd]:
        if store2.main_scope(scope) != scope or store2.session_of(scope) != session:
            continue
        try:
            st = store2.RunStore(cwd, scope)
            if not st.exists():
                continue
            state = st.load_state()
            chart = st.load_chart()
        except Exception:  # noqa: BLE001 -- an unreadable run is left out, not raised
            continue

        def label_of(node_id: str, chart=chart) -> str:
            try:
                node = chart.node(node_id)
            except Exception:  # noqa: BLE001
                return str(node_id)
            return node.label or node.id

        view = run_view(state, label_of)
        view["scope"] = scope
        out.append(view)
    return out


def collect(candidates: List[Dict[str, Any]], *,
            runs_of: Optional[Callable[[str, str], List[Dict[str, Any]]]] = None,
            common_of: Optional[Callable[[str], Optional[str]]] = None,
            queue_status: Optional[Callable[[str], Dict[str, Any]]] = None,
            pause_of: Optional[Callable[[str, set], Dict[str, Any]]] = None,
            previews_of: Callable[[str], Dict[str, Dict[str, Any]]] = read_previews,
            master_of: Callable[[str], Optional[str]] = read_master) -> Dict[str, Any]:
    """The tab's answer for ``candidates``: ``[{session, cwd, roles, project,
    state}]``, one per session of this daemon worth looking at.

    A candidate is kept when its roles name a merger or one of its runs is an
    ``improv-leader-v2`` run. Repositories are keyed by their git common dir,
    so two worktrees of one repository share one queue entry."""
    if runs_of is None:
        scopes_cache: Dict[str, List[str]] = {}
        runs_of = lambda cwd, session: leader_runs(cwd, session, scopes_cache)  # noqa: E731
    if common_of is None:
        from ..cflow import landing as cflow_landing
        common_of = cflow_landing.common_dir
    if queue_status is None or pause_of is None:
        from ..delayed_sweep import Queue
        from ..delayed_sweep_cli import pause_state
        queue = Queue()
        queue_status = queue_status or (lambda repo: queue.status(repo))
        pause_of = pause_of or (lambda repo, requested: pause_state(queue, repo, requested))

    sessions: List[Dict[str, Any]] = []
    repos: Dict[str, Dict[str, Any]] = {}
    requested_by_repo: Dict[str, set] = {}
    for cand in candidates:
        cwd = str(cand.get("cwd") or "")
        merger = is_merger(cand.get("roles") or ())
        # A session with no merge role is looked at only while it is live: an
        # exited worker's checkout cannot hold a leader run worth showing, and
        # the registry keeps thousands of them.
        if not cwd or (not merger and cand.get("state") == "exited"):
            continue
        runs = runs_of(cwd, str(cand.get("session") or ""))
        lead_runs = [r for r in runs if r.get("workflow") == LEADER_WORKFLOW]
        if not merger and not lead_runs:
            continue
        common = common_of(cwd)
        row = {k: cand.get(k) for k in ("session", "cwd", "roles", "project", "state")}
        row["repo"] = common
        row["runs"] = lead_runs or runs
        sessions.append(row)
        if common:
            repos.setdefault(common, {"common": common, "checkout": cwd, "sessions": []})
            repos[common]["sessions"].append(row["session"])
            requested = requested_by_repo.setdefault(common, set())
            for run in row["runs"]:
                for item in run.get("landing") or []:
                    if item.get("status") == "requested" and item.get("issue"):
                        requested.add(str(item["issue"]))

    for common, entry in repos.items():
        checkout = entry["checkout"]
        try:
            status = queue_status(checkout)
            pause = pause_of(checkout, requested_by_repo.get(common, set()))
            entry["sweep"] = sweep_view(status, pause)
        except Exception as exc:  # noqa: BLE001 -- shown on the tab, not raised
            entry["sweep"] = None
            entry["sweep_error"] = str(exc)
        previews = previews_of(checkout)
        master = master_of(checkout)
        entry["master"] = master
        entry["previews"] = len(previews)
        for row in sessions:
            if row["repo"] != common:
                continue
            for run in row["runs"]:
                for item in run.get("landing") or []:
                    item["preview"] = preview_for(item, previews, master)

    for row in sessions:
        pause = ((repos.get(row["repo"] or "") or {}).get("sweep") or {}).get("pause") or {}
        row["paused"] = bool(pause.get("paused"))
    sessions.sort(key=lambda r: (not r["paused"], str(r.get("session") or "")))
    return {"sessions": sessions, "repos": list(repos.values())}


def session_candidates(manager, mesh_mgr) -> List[Dict[str, Any]]:
    """Every session of this daemon with its cwd and mesh roles. Archived
    sessions are left out; held and exited ones stay (a held leader still
    owns its queue)."""
    out = []
    for s in manager.list():
        if getattr(s, "archived_at", None):
            continue
        name = s.sdef.name
        roles: List[str] = []
        try:
            for m in mesh_mgr.meshes_for_session(name) if mesh_mgr is not None else ():
                for role in (m.get("roles") or [m.get("role")]):
                    if role and role not in roles:
                        roles.append(role)
        except Exception:  # noqa: BLE001 -- a roster that cannot be read says no role
            pass
        cwd = s.sdef.cwd or ""
        state = "exited" if getattr(s, "exited", False) else "live"
        if state == "exited" and getattr(s, "held_at", None):
            state = "held"
        out.append({"session": name, "cwd": os.path.normpath(cwd) if cwd else "",
                    "roles": roles, "project": getattr(s.sdef, "project", None) or "",
                    "state": state})
    return out
