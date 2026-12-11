"""Merge status for the PR page's second tab (claunch-izik1).

Who merges on this daemon and where each stands: the sessions whose mesh role
is ``leader`` or ``merger``, and any session driving an ``improv-leader-v2``
run. For each such session the answer carries

* its v2 run -- status, the labels of the active nodes and a ``phase`` read
  off them (standby, integrating, repairing, reflecting, ...);
* the run's landing queue (``collections.landing``), each row with the
  preview merge the leader measured for it (``refs/claunch/preview/<branch>``,
  written by ``tools/preview_land.py`` only when the measurement passed) and
  whether that preview still sits on the current ``master``;

and for each repository those sessions merge into, the delayed sweep queue:
job counts by status and the jobs running, queued and lately failed. A failed
sweep pauses no merge since claunch-xavjh.4 -- the leader's handle-regression
files a P1 fix issue and spawns a worker -- so the tab shows no pause.

Everything is read from local files -- run state, the queue database, git
refs. No ``gh`` call is made, so the tab works without the forge.

The functions take their readers as arguments so the tests can feed them
fixtures; :func:`collect` wires the real ones.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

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
    ("handle-regression", "repairing"),
    ("batch-failed", "integrating"),
    ("checkpoint-hold", "integrating"),
    ("checkpoint-repair", "integrating"),
    ("checkpoint-check", "integrating"),
    ("integrate", "integrating"),
    ("integrate-direct", "integrating"),
    ("admission", "integrating"),
    ("admission-direct", "integrating"),
    ("integrate-preflight", "integrating"),
    ("integrate-preflight-direct", "integrating"),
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


#: The ``improv-leader-v2`` input that turns the pre-landing merge train on or
#: off for that leader run (claunch-q3fvj). The user named it
#: ``use-preview-test``; an input name takes no ``-`` (cflow2/inputs.NAME_RE).
PREVIEW_TEST_INPUT = "use_preview_test"


def preview_test_on(state: Dict[str, Any]) -> bool:
    """Whether the run measures its landing rows in the merge train before it
    merges them. Only an explicit ``false`` turns it off: a run started before
    the input existed holds no value and keeps the train it was started with."""
    inputs = (state.get("data") or {}).get("inputs") or {}
    return inputs.get(PREVIEW_TEST_INPUT) is not False


#: The ``improv-leader-v2`` input a person turns on to merge requests directly,
#: without the train (claunch-fg985). While it is on the leader reads no train,
#: so the daemon builds none from that run's rows (claunch-m8yfr).
EMERGENCY_MERGE_INPUT = "emergency_merge"


def emergency_merge_on(state: Dict[str, Any]) -> bool:
    """Whether the run is in emergency-merge mode. Only an explicit ``true``
    turns it on: a run started before the input existed holds no value."""
    inputs = (state.get("data") or {}).get("inputs") or {}
    return inputs.get(EMERGENCY_MERGE_INPUT) is True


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
        "preview_test": preview_test_on(state),
        "emergency_merge": emergency_merge_on(state),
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

def sweep_view(status: Dict[str, Any]) -> Dict[str, Any]:
    """The queue part of one repository: ``status`` is ``Queue.status(repo)``."""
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
    return {"counts": counts,
            "active": active[:ACTIVE_JOBS], "active_total": len(active),
            "failed": failed[:RECENT_FAILED]}


#: The title handle-regression gives a sweep failure's fix issue
#: (improv-leader-v2 ``handle-regression``: 「스윕 실패 수정: <job id> <첫 실패
#: 테스트>」). The board is searched by this prefix and the job id.
FIX_TITLE_PREFIX = "스윕 실패 수정:"


def fix_issue_for(job: Dict[str, Any], rows: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The fix issue handle-regression filed for the failed ``job``, read
    from the board ``rows``: an issue whose title starts with
    :data:`FIX_TITLE_PREFIX` followed by the job id as a whole word. Of
    several, an open one wins over a closed one, then the newest. ``None``
    when the board has none yet."""
    job_id = str(job.get("id") or "").strip()
    if not job_id:
        return None
    hits = []
    for row in rows:
        title = str(row.get("title") or "")
        if not title.startswith(FIX_TITLE_PREFIX):
            continue
        words = title[len(FIX_TITLE_PREFIX):].split()
        if words and words[0] == job_id:
            hits.append(row)
    if not hits:
        return None
    hits.sort(key=lambda r: (str(r.get("status") or "") == "closed",
                             _neg_text(str(r.get("created_at") or ""))))
    best = hits[0]
    return {k: best.get(k) for k in ("id", "title", "status", "assignee")}


def _neg_text(text: str) -> tuple:
    # newest first under an ascending sort
    return tuple(-ord(c) for c in text)


def attach_fix_issues(repos: Iterable[Dict[str, Any]],
                      rows_of: Callable[[Dict[str, Any]], Optional[List[Dict[str, Any]]]]) -> None:
    """Set ``fix`` on every failed job of every repository entry: the fix
    issue (:func:`fix_issue_for`) or ``None`` when none is filed. ``rows_of``
    answers a repository entry's board rows, or ``None`` when the board
    cannot be read -- then ``fix_unknown`` is set instead, so the tab does
    not call a fix issue missing that it could not look for."""
    for entry in repos:
        sweep = entry.get("sweep") or {}
        failed = sweep.get("failed") or []
        if not failed:
            continue
        rows = rows_of(entry)
        for job in failed:
            if rows is None:
                job["fix"] = None
                job["fix_unknown"] = True
            else:
                job["fix"] = fix_issue_for(job, rows)
                job.pop("fix_unknown", None)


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


def _scopes_by_session(cwd: str) -> Dict[str, List[Tuple[str, Optional[str]]]]:
    """``cwd``'s main run slots by the session that drives each, with the
    run's workflow when the daemon's run index knows it (else None).

    Listed once per cwd per caller pass. The clocks call
    :func:`leader_runs` for every session record that is not archived
    (3,829 on 2026-12-11, 1,315 slots in the main checkout): matching every
    slot against every session was 9.3 million ``main_scope`` calls, and
    reading each run's state to learn its workflow 2,619 state reads, 2.8 s
    CPU per git activity pass. Through the index (:mod:`daemon.run_index`)
    a run's workflow is kept between passes, so only the runs of the asked
    workflow are read (claunch-gq6pq)."""
    from ..cflow2 import store as store2
    from . import run_index

    by_session: Dict[str, List[Tuple[str, Optional[str]]]] = {}
    index = run_index.current()
    slots = index.slots(cwd) if index is not None else None
    if slots is not None:
        for slot in slots:
            if store2.main_scope(slot.scope) == slot.scope:
                by_session.setdefault(store2.session_of(slot.scope), []).append(
                    (slot.scope, slot.workflow))
        return by_session
    try:
        listed = store2.list_scopes(cwd)
    except (OSError, ValueError):
        listed = []
    for scope in listed:
        if store2.main_scope(scope) == scope:
            by_session.setdefault(store2.session_of(scope), []).append((scope, None))
    return by_session


def leader_runs(cwd: str, session: str,
                scopes_cache: Optional[Dict[str, Any]] = None, *,
                workflow: Optional[str] = None) -> List[Dict[str, Any]]:
    """The main-slot v2 runs of ``session`` in ``cwd`` (a side or nested run is
    not the session's merge state). ``scopes_cache`` keeps one directory
    listing per cwd across the calls of one :func:`collect` -- the main
    checkout holds hundreds of slots and most sessions stand in it.

    ``workflow`` keeps only the runs of that workflow, and leaves the others
    out before their chart is read. The clocks ask for ``improv-leader-v2``
    runs only; reading every session's chart to drop it afterwards was 88% of
    a merge train step (claunch-1jy63.3: 276 charts, 9.7 s CPU of 11.0 s)."""
    from ..cflow2 import store as store2

    out: List[Dict[str, Any]] = []
    cache = scopes_cache if scopes_cache is not None else {}
    if cwd not in cache:
        cache[cwd] = _scopes_by_session(cwd)
    for scope, known in cache[cwd].get(session, ()):
        if workflow is not None and known is not None and known != workflow:
            continue
        try:
            st = store2.RunStore(cwd, scope)
            if not st.exists():
                continue
            state = st.load_state()
            if workflow is not None and state.get("workflow") != workflow:
                continue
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
    if queue_status is None:
        from ..delayed_sweep import Queue
        queue = Queue()
        queue_status = lambda repo: queue.status(repo)  # noqa: E731

    sessions: List[Dict[str, Any]] = []
    repos: Dict[str, Dict[str, Any]] = {}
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

    for common, entry in repos.items():
        checkout = entry["checkout"]
        try:
            entry["sweep"] = sweep_view(queue_status(checkout))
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

    sessions.sort(key=lambda r: str(r.get("session") or ""))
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
