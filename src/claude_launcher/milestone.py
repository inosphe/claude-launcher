"""The milestone scheduler's deterministic steps (``claunch milestone``).

A milestone spec (``docs/work-spec.md`` 「planner」) puts one planning-tool
milestone on the board: an epic with external ref ``spec:<name>:milestone``,
its scopes (``type: task``, one fingerprint each) as direct children, and at
most one human check (``type: chore``, label ``human``) blocked by every
scope. The scheduler workflow (``workflows/v2/milestone-scheduler-v2.yaml``)
walks that epic; this module is the part of the walk that must not depend on
an agent's reading of the board:

- :func:`find_epic` -- the epic by its external ref. None is an error, never a
  new epic: a Fleet launch run again with the same spec name finds the same
  one (issue ③).
- :func:`state` -- what the scheduler does next: ``assign``, ``wait``,
  ``confirm`` or ``done``. ``ready`` being empty is not ``done``: deferred,
  decision-wait and blocked scopes keep the milestone waiting.
- :func:`ready` -- the one fixed query, :func:`ready_args`. It names the epic
  as ``--parent`` and never ``--recursive``/``--epic``, so a grandchild (a
  worker's own sub-issue under a scope) is never handed out.
- :func:`assign` -- one ready scope to one worker, with a board comment.
- :func:`integrate` -- the merge: integration HEAD + the worker's result into
  a candidate, tested in a temporary worktree. Only a passing candidate moves
  the integration branch (fast-forward) and closes the scope, with the three
  SHAs (design base, worker result, merge) in a comment. A failing one leaves
  the ref and the scope as they were.
- :func:`record_failure`, :func:`mark_decision`, :func:`request_confirm` --
  the board writes around those.

The board is reached through ``claunch beads`` (:class:`CliBoard`); tests pass
a fake with the same methods.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional

from . import workspec, workspec_import

#: A scope whose design waits on a question only a person answers.
LABEL_DECISION = "decision-wait"
#: A scope with an open reconcile request: no merge or close until it clears.
LABEL_RECONCILE = "reconcile"
#: The human check's label (the import gives ``assignee: human`` this label).
LABEL_HUMAN = "human"
#: Failures of one scope (worker or merge candidate) before it is deferred.
DEFAULT_FAIL_LIMIT = 3
#: Scopes in progress at once on a first run.
DEFAULT_CONCURRENCY = 1

ASSIGNED = "MILESTONE ASSIGNED"
MERGED = "MILESTONE MERGED"
CANDIDATE_FAILED = "MERGE CANDIDATE FAILED"
SCOPE_FAILED = "SCOPE FAILED"
UNREACHABLE = "GDS6 UNREACHABLE"
DEFERRED = "DEFERRED"
DECISION_WAIT = "DECISION WAIT"
DECISION_CLEARED = "DECISION ANSWERED"
CONFIRM_REQUESTED = "CONFIRM REQUESTED"
#: Comment prefixes that count toward a scope's failure limit. An
#: unreachable planner is counted apart and never defers a scope.
COUNTED_FAILURES = (CANDIDATE_FAILED, SCOPE_FAILED)
FAILURE_KINDS = {"candidate": CANDIDATE_FAILED, "worker": SCOPE_FAILED,
                 "unreachable": UNREACHABLE}


class MilestoneError(Exception):
    """A step that cannot run: no epic, a scope that is not one, a dirty or
    misplaced integration worktree."""


def epic_ref(name: str) -> str:
    return f"spec:{name}:{workspec.MILESTONE_KEY}"


def ready_args(epic: str) -> List[str]:
    """The fixed ready query. Direct children only: no ``--recursive``, no
    ``--epic`` (``docs/milestone.md``)."""
    return ["ready", "--parent", epic, "--unassigned", "--type", "task",
            "--sort", "priority"]


# --------------------------------------------------------------------------- #
# the board
# --------------------------------------------------------------------------- #

def _rows(data) -> List[dict]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        return [r for r in data.get("issues") or [] if isinstance(r, dict)]
    return []


class CliBoard:
    """The board through ``claunch beads`` in ``cwd`` (the repository whose
    board holds the milestone; a worktree resolves to its root's board)."""

    def __init__(self, cwd: Optional[str] = None) -> None:
        self.cwd = cwd or os.getcwd()

    def run(self, args: List[str]):
        proc = subprocess.run(
            [sys.executable, "-m", "claude_launcher.cli", "beads", *args, "--json"],
            cwd=self.cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False)
        if proc.returncode != 0:
            raise MilestoneError(f"claunch beads {args[0]} failed: "
                                 f"{(proc.stderr or proc.stdout).strip()}")
        try:
            return json.loads(proc.stdout) if proc.stdout.strip() else None
        except ValueError:
            return None

    def list_label(self, label: str) -> List[dict]:
        return _rows(self.run(["list", "--all", "--limit", "0", "--label", label]))

    def show(self, issue: str) -> dict:
        data = self.run(["show", issue])
        if isinstance(data, list):
            data = data[0] if data else None
        if not isinstance(data, dict):
            raise MilestoneError(f"{issue}: not on the board")
        return data

    def ready(self, epic: str) -> List[dict]:
        return _rows(self.run(ready_args(epic)))

    def update(self, issue: str, *args: str) -> None:
        self.run(["update", issue, *args])

    def comment(self, issue: str, text: str) -> None:
        self.run(["comments", "add", issue, text])

    def close(self, issue: str, reason: str) -> None:
        self.run(["close", issue, "--reason", reason])

    def defer(self, issue: str) -> None:
        self.run(["defer", issue])


# --------------------------------------------------------------------------- #
# reading the milestone
# --------------------------------------------------------------------------- #

def find_epic(board, name: str) -> dict:
    """The milestone epic of spec ``name``. Missing or doubled is an error:
    the scheduler stops and says so, it never creates one."""
    ref = epic_ref(name)
    rows = [r for r in board.list_label(f"spec:{name}")
            if r.get("external_ref") == ref]
    if not rows:
        raise MilestoneError(
            f"no milestone epic with external ref {ref!r} on this board: "
            f"import the milestone spec {name!r} first (claunch spec import)")
    if len(rows) > 1:
        raise MilestoneError(
            f"{len(rows)} issues carry external ref {ref!r} "
            f"({', '.join(r['id'] for r in rows)}): one milestone has one epic")
    return rows[0]


def planner_of(board, epic: str) -> dict:
    """The planner block the epic's body records (the import's canonical
    copy, ``## 계획 도구 연결``)."""
    rec = workspec_import.recorded_planner(board.show(epic).get("description") or "")
    if not isinstance(rec, dict):
        raise MilestoneError(f"{epic}: the epic records no readable planner block")
    return rec


def children(board, name: str, epic: str) -> List[dict]:
    """The epic's direct children (parent-child dependents), as list rows
    (labels, assignee, status, type)."""
    direct = {d.get("id") for d in board.show(epic).get("dependents") or []
              if d.get("dependency_type") == "parent-child"}
    return [r for r in board.list_label(f"spec:{name}") if r.get("id") in direct]


def _labels(row: dict) -> List[str]:
    return list(row.get("labels") or [])


def is_check(row: dict) -> bool:
    return row.get("issue_type") == "chore" and LABEL_HUMAN in _labels(row)


def is_scope(row: dict) -> bool:
    return row.get("issue_type") == "task" and LABEL_HUMAN not in _labels(row)


def state(board, name: str, *, concurrency: int = DEFAULT_CONCURRENCY) -> dict:
    """Where the milestone stands and what the scheduler does next.

    ``next`` is ``assign`` (a ready scope and room under ``concurrency``),
    ``wait`` (scopes remain open: active, deferred, decision-wait, blocked or
    ready without room), ``confirm`` (every scope closed, the human check
    open) or ``done``. Decision-wait and deferred scopes take no room: the
    other scopes proceed past them."""
    epic = find_epic(board, name)
    kids = children(board, name, epic["id"])
    scopes = [r for r in kids if is_scope(r)]
    checks = [r for r in kids if is_check(r)]
    # The query's own order (priority) is the assignment order.
    order = [r.get("id") for r in board.ready(epic["id"])]
    out: Dict[str, List[str]] = {k: [] for k in (
        "closed", "deferred", "decision", "reconcile", "active", "ready", "blocked")}
    for r in scopes:
        sid, status = r["id"], r.get("status")
        if status == "closed":
            out["closed"].append(sid)
        elif status == "deferred":
            out["deferred"].append(sid)
        elif LABEL_DECISION in _labels(r):
            out["decision"].append(sid)
        elif r.get("assignee"):
            out["active"].append(sid)
            if LABEL_RECONCILE in _labels(r):
                out["reconcile"].append(sid)
        elif sid in order:
            out["ready"].append(sid)
        else:
            out["blocked"].append(sid)
    check = checks[0] if checks else None
    open_scopes = len(scopes) - len(out["closed"])
    if out["ready"] and len(out["active"]) < max(1, concurrency):
        nxt = "assign"
    elif open_scopes:
        nxt = "wait"
    elif check is not None and check.get("status") != "closed":
        nxt = "confirm"
    else:
        nxt = "done"
    out["ready"].sort(key=order.index)
    return {"spec": name, "epic": epic["id"], "next": nxt,
            "check": check["id"] if check else None,
            "check_status": check.get("status") if check else None,
            "scopes": len(scopes), "concurrency": max(1, concurrency), **out}


def ready(board, name: str) -> List[dict]:
    """The fixed query's rows: the epic's direct, unassigned task children."""
    epic = find_epic(board, name)
    return [r for r in board.ready(epic["id"]) if is_scope(r)]


def _scope(board, name: str, scope: str) -> dict:
    epic = find_epic(board, name)
    for r in children(board, name, epic["id"]):
        if r.get("id") == scope:
            if not is_scope(r):
                raise MilestoneError(
                    f"{scope}: not a scope of milestone {name} (a "
                    f"{r.get('issue_type')}{', human' if is_check(r) else ''}) — "
                    "the human check is never assigned or merged")
            return r
    raise MilestoneError(f"{scope}: not a direct child of the milestone epic "
                         f"{epic['id']}")


def _comments(board, issue: str) -> List[str]:
    return [str(c.get("text") or "") for c in board.show(issue).get("comments") or []]


# --------------------------------------------------------------------------- #
# writing
# --------------------------------------------------------------------------- #

def assign(board, name: str, scope: str, worker: str, *,
           concurrency: int = DEFAULT_CONCURRENCY, by: str = "") -> dict:
    """Give ready ``scope`` to ``worker``: assignee + one comment."""
    row = _scope(board, name, scope)
    st = state(board, name, concurrency=concurrency)
    if scope not in st["ready"]:
        raise MilestoneError(f"{scope}: not ready (status {row.get('status')}, "
                             f"assignee {row.get('assignee') or '-'})")
    if st["next"] != "assign":
        raise MilestoneError(f"{scope}: {len(st['active'])} scope(s) in progress "
                             f"already, concurrency {st['concurrency']}")
    board.update(scope, "--assignee", worker)
    board.comment(scope, f"{ASSIGNED}: {worker}" + (f" (by {by})" if by else ""))
    return {"scope": scope, "worker": worker}


def failures(board, scope: str) -> Dict[str, int]:
    texts = _comments(board, scope)
    return {"counted": sum(t.startswith(COUNTED_FAILURES) for t in texts),
            "unreachable": sum(t.startswith(UNREACHABLE) for t in texts)}


def record_failure(board, name: str, scope: str, kind: str, detail: str, *,
                   limit: int = DEFAULT_FAIL_LIMIT) -> dict:
    """One failure on ``scope``. ``candidate``/``worker`` count toward
    ``limit`` and defer the scope when it is reached; ``unreachable`` (the
    planner could not be reached) is counted apart and never defers."""
    if kind not in FAILURE_KINDS:
        raise MilestoneError(f"kind: one of {', '.join(FAILURE_KINDS)}")
    _scope(board, name, scope)
    board.comment(scope, f"{FAILURE_KINDS[kind]}: {detail}".strip())
    counts = failures(board, scope)
    deferred = kind != "unreachable" and counts["counted"] >= limit
    if deferred:
        board.defer(scope)
        board.comment(scope, f"{DEFERRED}: {counts['counted']} failure(s), "
                             f"limit {limit} — a person picks it up again "
                             "(br undefer)")
    return {"scope": scope, "kind": kind, **counts, "limit": limit,
            "deferred": deferred}


def mark_decision(board, name: str, scope: str, url: str = "", *,
                  clear: bool = False) -> dict:
    """Put ``scope`` in (or take it out of) decision wait. The answer is a
    person's, on the planner's delivery screen ``url``: nothing here answers."""
    row = _scope(board, name, scope)
    has = LABEL_DECISION in _labels(row)
    if clear:
        if has:
            board.update(scope, "--remove-label", LABEL_DECISION)
            board.comment(scope, DECISION_CLEARED)
    elif not has:
        board.update(scope, "--add-label", LABEL_DECISION)
        board.comment(scope, f"{DECISION_WAIT}: {url}".rstrip(": "))
    return {"scope": scope, "decision": not clear}


def request_confirm(board, name: str, head: str = "") -> dict:
    """Ask for the human check once every scope is closed. Refused while any
    scope is open -- deferred and decision-wait scopes included."""
    st = state(board, name)
    if st["next"] != "confirm":
        raise MilestoneError(
            f"milestone {name} is {st['next']!r}: the check is requested only "
            "when every scope is closed and the check is open "
            f"(deferred {st['deferred']}, decision {st['decision']}, "
            f"active {st['active']}, blocked {st['blocked']}, ready {st['ready']})")
    line = f"{CONFIRM_REQUESTED} @ {head}".rstrip(" @")
    if not any(t.startswith(CONFIRM_REQUESTED) for t in _comments(board, st["check"])):
        board.comment(st["check"], line)
        return {"check": st["check"], "requested": True}
    return {"check": st["check"], "requested": False}


# --------------------------------------------------------------------------- #
# the integration branch
# --------------------------------------------------------------------------- #

def _git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False)
    if check and proc.returncode != 0:
        raise MilestoneError(f"git {' '.join(args)} in {cwd}: "
                             f"{(proc.stderr or proc.stdout).strip()}")
    return proc


def ensure_worktree(planner: dict, path: str) -> dict:
    """The scheduler's own worktree of the integration branch, at ``path``,
    from the planner's ``repo``. The branch starts at ``base_branch`` when it
    does not exist yet. An existing worktree there is kept when it holds the
    branch."""
    repo, branch, base = (str(planner.get(k) or "") for k in
                          ("repo", "integration_branch", "base_branch"))
    if not (repo and branch and base):
        raise MilestoneError("planner: repo, integration_branch and base_branch "
                             "are required")
    path = os.path.abspath(path)
    if os.path.isdir(path) and os.listdir(path):
        have = _git(path, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
        if have != branch:
            raise MilestoneError(f"{path}: exists and is not a worktree of {branch} "
                                 f"(HEAD {have or 'detached/none'})")
        created = False
    else:
        exists = _git(repo, "rev-parse", "--verify", "--quiet",
                      f"refs/heads/{branch}", check=False).returncode == 0
        if exists:
            _git(repo, "worktree", "add", path, branch)
        else:
            _git(repo, "worktree", "add", "-b", branch, path, base)
        created = True
    head = _git(path, "rev-parse", "HEAD").stdout.strip()
    return {"worktree": path, "branch": branch, "head": head, "created": created}


def _run_test(cmd: str, cwd: str, timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              check=False)
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(cmd, 124, exc.stdout or "",
                                           f"timed out after {timeout}s")


def _tail(text: str, n: int = 20) -> str:
    return "\n".join((text or "").strip().splitlines()[-n:])


def integrate(board, name: str, scope: str, *, worktree: str, branch: str,
              worker_sha: str, base_sha: str, test_cmd: str,
              scratch: Optional[str] = None, partial: bool = False,
              limit: int = DEFAULT_FAIL_LIMIT, timeout: int = 3600) -> dict:
    """Merge one worker result into the integration branch, or leave it.

    ``worktree`` is the scheduler's worktree of ``branch``. The candidate is
    ``branch``'s HEAD merged with ``worker_sha`` (``--no-ff``) in a temporary
    detached worktree, and ``test_cmd`` runs there. Only when it passes and
    HEAD has not moved meanwhile does ``branch`` fast-forward to it and the
    scope close, with the three SHAs on the scope. A failing candidate is a
    ``candidate`` failure (:func:`record_failure`): the ref and the scope
    status stay as they were.

    ``result`` is ``merged``, ``failed``, ``held`` (a partial result, a
    reconcile request or a decision wait -- nothing written) or ``stale``
    (HEAD moved during the test -- nothing written; run it again)."""
    row = _scope(board, name, scope)
    labels = _labels(row)
    if row.get("status") == "closed":
        raise MilestoneError(f"{scope}: already closed")
    if partial or LABEL_RECONCILE in labels or LABEL_DECISION in labels:
        why = ("a partial result is not merged" if partial else
               "a reconcile request is open" if LABEL_RECONCILE in labels else
               "it waits on a decision")
        return {"scope": scope, "result": "held", "why": why}
    have = _git(worktree, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
    if have != branch:
        raise MilestoneError(f"{worktree}: HEAD is {have or 'detached'}, not {branch}")
    if _git(worktree, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise MilestoneError(f"{worktree}: uncommitted changes in the integration "
                             "worktree")
    for sha in (worker_sha, base_sha):
        if _git(worktree, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            raise MilestoneError(f"{sha}: no such commit in {worktree}")
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    worker_full = _git(worktree, "rev-parse", worker_sha).stdout.strip()
    base_full = _git(worktree, "rev-parse", base_sha).stdout.strip()

    tmp = tempfile.mkdtemp(prefix=f"cand-{scope}-", dir=scratch)
    os.rmdir(tmp)  # git worktree add wants to create it
    try:
        _git(worktree, "worktree", "add", "--detach", tmp, head)
        merge = _git(tmp, "-c", "user.name=claunch milestone",
                     "-c", "user.email=milestone@claunch.invalid",
                     "merge", "--no-ff", "--no-edit", "-m",
                     f"milestone {name}: merge {scope} ({worker_full[:12]})",
                     worker_full, check=False)
        if merge.returncode != 0:
            detail = f"@ {head[:12]} + {worker_full[:12]}: merge conflict\n" \
                     + _tail(merge.stdout + merge.stderr)
            return {"scope": scope, "result": "failed", "stage": "merge",
                    "head": head, **record_failure(board, name, scope, "candidate",
                                                   detail, limit=limit)}
        candidate = _git(tmp, "rev-parse", "HEAD").stdout.strip()
        test = _run_test(test_cmd, tmp, timeout)
        if test.returncode != 0:
            detail = (f"@ {head[:12]} + {worker_full[:12]} = {candidate[:12]}: "
                      f"`{test_cmd}` exit {test.returncode}\n"
                      + _tail(test.stdout + "\n" + test.stderr))
            return {"scope": scope, "result": "failed", "stage": "test",
                    "head": head, "candidate": candidate,
                    **record_failure(board, name, scope, "candidate", detail,
                                     limit=limit)}
        if _git(worktree, "rev-parse", "HEAD").stdout.strip() != head:
            return {"scope": scope, "result": "stale", "head": head,
                    "candidate": candidate}
        _git(worktree, "merge", "--ff-only", candidate)
        board.close(scope, f"merged into {branch} at {candidate}")
        board.comment(scope, f"{MERGED}\n- design base: {base_full}\n"
                             f"- worker result: {worker_full}\n"
                             f"- merge: {candidate}\n- integration branch: {branch} "
                             f"(was {head})")
        return {"scope": scope, "result": "merged", "head": head,
                "base": base_full, "worker": worker_full, "merge": candidate}
    finally:
        _git(worktree, "worktree", "remove", "--force", tmp, check=False)
        shutil.rmtree(tmp, ignore_errors=True)
        _git(worktree, "worktree", "prune", check=False)
