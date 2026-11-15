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
- :func:`record_failure`, :func:`mark_decision`, :func:`hold`, :func:`adopt`,
  :func:`request_confirm` -- the board writes around those.

Two rules from the first real run (claunch-60fzx, gds6-szil.24.2) live here
and not in the workflow prose: a scope the scheduler has put on ``hold`` (a
question to the user about it is open) is never merged or closed, and a
worker result whose own commits were authored before the scope was assigned
is held until the user approves adopting them (``ADOPT APPROVED``).

The board is reached through ``claunch beads`` (:class:`CliBoard`); tests pass
a fake with the same methods.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from typing import Dict, List, Optional

from . import workspec, workspec_import

#: A scope whose design waits on a question only a person answers.
LABEL_DECISION = "decision-wait"
#: A scope with an open reconcile request: no merge or close until it clears.
LABEL_RECONCILE = "reconcile"
#: A scope the scheduler holds while a question to the user about it is open
#: (claunch-60fzx): no merge or close, and no assignment, until it is released.
LABEL_HOLD = "hold"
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
HOLD = "HOLD"
HOLD_RELEASED = "HOLD RELEASED"
ADOPT_APPROVED = "ADOPT APPROVED"
#: Seconds a worker commit may be authored before its scope's assignment and
#: still count as made for it (the board's clock and git's are one machine's,
#: rounded to the second).
ASSIGN_SLACK = 60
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


#: The planner fields a person may change on the epic (claunch-dwwyx): the
#: work values a Fleet launch shows and never takes as input. The connection
#: identity (``format``, ``kind``, ``workspace``, ``project``, ``milestone``)
#: is the import's and is not edited here.
PLANNER_EDITABLE = ("candidate_test", "command", "server", "repo",
                    "base_branch", "integration_branch")
PLANNER_CHANGED = "PLANNER CHANGED"


def _replace_section(body: str, heading: str, text: str) -> str:
    """``body`` with the text under ``heading`` (up to the next ``## ``)
    replaced by ``text``; appended as a new section when there is none."""
    lines = (body or "").splitlines()
    for i, line in enumerate(lines):
        if line.strip() == heading:
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("## ")),
                       len(lines))
            tail = lines[end:]
            return "\n".join([*lines[:i + 1], text, *([""] + tail if tail else [])]).rstrip() + "\n"
    return (body or "").rstrip() + f"\n\n{heading}\n{text}\n"


def set_planner(board, name: str, changes: Dict[str, str], *, by: str) -> dict:
    """Change work values in the epic's recorded planner block and leave a
    board comment that says so (claunch-dwwyx, requirement 6: a one-off
    test command is an edit of the epic, not a Fleet input). Every key must
    be one of :data:`PLANNER_EDITABLE` and every value non-empty. A value
    equal to the recorded one changes nothing. Answers ``{epic, changed:
    [{key, old, new}]}``; ``changed`` empty means the board was not written.

    The import compares the planner block on a rerun and refuses one that
    differs (``workspec_import`` preflight), so an edit made here is seen,
    named, by the next import of the same spec."""
    bad = sorted(set(changes) - set(PLANNER_EDITABLE))
    if bad:
        raise MilestoneError(f"planner: {', '.join(bad)} cannot be changed here; "
                             f"one of {', '.join(PLANNER_EDITABLE)}")
    empty = sorted(k for k, v in changes.items() if not str(v or "").strip())
    if empty:
        raise MilestoneError(f"planner: an empty value for {', '.join(empty)}")
    if not str(by or "").strip():
        raise MilestoneError("planner: --by names who changed it (it goes on the board)")
    epic = find_epic(board, name)
    body = board.show(epic["id"]).get("description") or ""
    current = workspec_import.recorded_planner(body)
    if not isinstance(current, dict):
        raise MilestoneError(f"{epic['id']}: the epic records no readable planner block")
    changed = [{"key": k, "old": str(current.get(k) or ""), "new": str(v).strip()}
               for k, v in changes.items() if str(current.get(k) or "") != str(v).strip()]
    if not changed:
        return {"epic": epic["id"], "changed": []}
    new = dict(current)
    for c in changed:
        new[c["key"]] = c["new"]
    board.update(epic["id"], "--description", _replace_section(
        body, workspec_import.PLANNER_HEADING, workspec_import.planner_block(new)))
    board.comment(epic["id"], f"{PLANNER_CHANGED} by {by.strip()}: " + "; ".join(
        f"{c['key']}: {c['old']!r} -> {c['new']!r}" for c in changed)
        + ". 같은 명세를 다시 import 하면 import 가 이 차이를 이유로 거절한다 — "
          "명세 쪽을 같은 값으로 고치거나 이 값을 되돌린 뒤 import 한다.")
    return {"epic": epic["id"], "changed": changed}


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
    other scopes proceed past them. A held scope (``held``) is never ready:
    an unassigned one waits in ``blocked`` until the hold is released."""
    epic = find_epic(board, name)
    kids = children(board, name, epic["id"])
    scopes = [r for r in kids if is_scope(r)]
    checks = [r for r in kids if is_check(r)]
    # The query's own order (priority) is the assignment order.
    order = [r.get("id") for r in board.ready(epic["id"])]
    out: Dict[str, List[str]] = {k: [] for k in (
        "closed", "deferred", "decision", "reconcile", "held", "active", "ready",
        "blocked")}
    for r in scopes:
        sid, status = r["id"], r.get("status")
        if status != "closed" and LABEL_HOLD in _labels(r):
            out["held"].append(sid)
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
        elif sid in order and LABEL_HOLD not in _labels(r):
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
    # Who holds what (claunch-n5fvj): every open scope with an assignee,
    # under that worker, in the scopes' board order. Decision-wait and held
    # scopes stay under their worker -- they take no room, but the worker is
    # still the one waiting on them.
    assignments: Dict[str, List[str]] = {}
    for r in scopes:
        if r.get("status") not in ("closed", "deferred") and r.get("assignee"):
            assignments.setdefault(str(r["assignee"]), []).append(r["id"])
    return {"spec": name, "epic": epic["id"], "next": nxt,
            "check": check["id"] if check else None,
            "check_status": check.get("status") if check else None,
            "scopes": len(scopes), "concurrency": max(1, concurrency),
            "assignments": assignments, **out}


#: A scope's state as the Fleet status panel names it (claunch-n5fvj).
SCOPE_STATES = ("waiting", "active", "decision", "candidate", "merged", "failed")
DESIGN = "DESIGN"
SCOPE_REPORT = "SCOPE REPORT"
_HOLD_LINE = re.compile(r"^HOLD:\s*(.*?)(?:\s+\(by ([^()]+)\))?\s*$", re.S)
_DESIGN_LINE = re.compile(r"^DESIGN\s+(\S+)\s+@\s+(\S+)")
_BASE_BRANCH = re.compile(r"브랜치\s+(\S+)")
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


def scope_rows(board, name: str) -> List[dict]:
    """One row per scope of milestone ``name`` for the Fleet status panel,
    in the board's priority order: what state it is in, who holds it and
    what the board says of its design and its result.

    ``state`` is one of :data:`SCOPE_STATES`: ``merged`` (closed),
    ``failed`` (deferred at the failure limit), ``decision`` (the
    decision-wait label), ``candidate`` (assigned, and the worker's
    ``SCOPE REPORT`` is newer than the last assignment and than any merge
    candidate failure -- the scheduler has a result to try), ``active``
    (assigned otherwise) and ``waiting`` (unassigned: ready or blocked).
    ``held`` and ``reconcile`` are flags beside the state. ``design`` and
    ``base_sha``/``branch`` come from the newest ``DESIGN <run> @ <sha>``
    comment and its base line; ``frame`` from the external ref
    ``spec:<name>:<frame>``; ``decision_url`` from the newest ``DECISION
    WAIT`` while the label is on; ``hold_reason``/``hold_by`` from the
    newest ``HOLD: <reason> (by <who>)`` while the label is on, as written
    (what the scheduler asked the user). Reads only."""
    epic = find_epic(board, name)
    scopes = sorted((r for r in children(board, name, epic["id"]) if is_scope(r)),
                    key=lambda r: (r.get("priority") if isinstance(r.get("priority"), int)
                                   else 99, str(r.get("id"))))
    prefix = f"spec:{name}:"
    rows: List[dict] = []
    for r in scopes:
        labels = _labels(r)
        comments = board.show(r["id"]).get("comments") or []
        texts = [str(c.get("text") or "") for c in comments]
        row = {"id": r["id"], "title": r.get("title") or "",
               "status": r.get("status"), "worker": r.get("assignee") or "",
               "held": LABEL_HOLD in labels, "reconcile": LABEL_RECONCILE in labels,
               "frame": "", "design": "", "base_sha": "", "branch": "",
               "decision_url": "", "decision_reason": "", "merge": "",
               "hold_reason": "", "hold_by": "",
               "assigned_at": "", "failures": {
                   "counted": sum(t.startswith(COUNTED_FAILURES) for t in texts),
                   "unreachable": sum(t.startswith(UNREACHABLE) for t in texts)}}
        ref = str(r.get("external_ref") or "")
        if ref.startswith(prefix):
            row["frame"] = ref[len(prefix):]
        last = {"assigned": -1, "report": -1, "failed": -1}
        for i, (c, t) in enumerate(zip(comments, texts)):
            if t.startswith(ASSIGNED):
                last["assigned"] = i
                row["assigned_at"] = str(c.get("created_at") or "")
            elif t.startswith(SCOPE_REPORT):
                last["report"] = i
            elif t.startswith(CANDIDATE_FAILED):
                last["failed"] = i
            elif t.startswith(DESIGN + " "):
                m = _DESIGN_LINE.match(t)
                if m:
                    row["design"] = m.group(1)
                    sha = m.group(2)
                    row["base_sha"] = sha if _SHA.fullmatch(sha) else ""
                    b = _BASE_BRANCH.search(t)
                    row["branch"] = b.group(1) if b and b.group(1) != "없음" else ""
            elif t.startswith(DECISION_WAIT):
                body = t[len(DECISION_WAIT):].lstrip(": ").strip()
                url, _, why = body.partition(" — ")
                row["decision_url"], row["decision_reason"] = url.strip(), why.strip()
            elif t.startswith(HOLD + ":"):
                m = _HOLD_LINE.match(t)
                row["hold_reason"], row["hold_by"] = (m.group(1).strip(), m.group(2) or "") if m else ("", "")
            elif t.startswith(HOLD_RELEASED):
                row["hold_reason"] = row["hold_by"] = ""
            elif t.startswith(MERGED):
                m = re.search(r"- merge:\s*(\S+)", t)
                row["merge"] = m.group(1) if m else ""
        status = r.get("status")
        if status == "closed":
            state = "merged"
        elif status == "deferred":
            state = "failed"
        elif LABEL_DECISION in labels:
            state = "decision"
        elif r.get("assignee"):
            state = ("candidate" if last["report"] > max(last["assigned"], last["failed"])
                     else "active")
        else:
            state = "waiting"
        if state != "decision":
            row["decision_url"] = row["decision_reason"] = ""
        if not row["held"]:
            row["hold_reason"] = row["hold_by"] = ""
        row["state"] = state
        rows.append(row)
    return rows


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


def _when(stamp) -> Optional[float]:
    """A board comment's ``created_at`` as epoch seconds, None if unreadable."""
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def assigned_at(board, scope: str) -> Optional[float]:
    """When ``scope`` was last assigned: its newest ``MILESTONE ASSIGNED``
    comment's time. None when there is none or it carries no time."""
    times = [_when(c.get("created_at")) for c in board.show(scope).get("comments") or []
             if str(c.get("text") or "").startswith(ASSIGNED)]
    times = [t for t in times if t is not None]
    return max(times) if times else None


def adopted(board, scope: str) -> List[str]:
    """The commit SHAs (or prefixes) the user approved adopting for ``scope``."""
    out: List[str] = []
    for text in _comments(board, scope):
        if text.startswith(ADOPT_APPROVED):
            out += re.findall(r"\b[0-9a-f]{7,40}\b", text.split("(by", 1)[0])
    return out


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
                  clear: bool = False, reason: str = "") -> dict:
    """Put ``scope`` in (or take it out of) decision wait. The answer is a
    person's, on the planner's delivery screen ``url``: nothing here answers.
    ``reason`` says what waits when it is not a planner question -- a design
    start the planner refused (gds6-worker exit 6, an open old run on another
    base) or a packet whose base differs from the current one (claunch-60fzx):
    the user picks a fresh design or the reuse."""
    row = _scope(board, name, scope)
    has = LABEL_DECISION in _labels(row)
    if clear:
        if has:
            board.update(scope, "--remove-label", LABEL_DECISION)
            board.comment(scope, DECISION_CLEARED)
    elif not has:
        board.update(scope, "--add-label", LABEL_DECISION)
        line = f"{DECISION_WAIT}: {url}".rstrip(": ")
        board.comment(scope, f"{line} — {reason}" if reason else line)
    return {"scope": scope, "decision": not clear}


def hold(board, name: str, scope: str, reason: str = "", *,
         release: bool = False, by: str = "") -> dict:
    """Hold ``scope`` while a question to the user about it is open, or
    release it. A held scope is not merged or closed (:func:`integrate`
    answers ``held``) and not assigned (:func:`state` keeps it out of
    ``ready``). The scheduler holds before it asks and releases when the
    answer has come (claunch-60fzx: a scope merged at 23:28 while the user's
    answer to the question about it came at 23:31)."""
    row = _scope(board, name, scope)
    has = LABEL_HOLD in _labels(row)
    who = f" (by {by})" if by else ""
    if release:
        if has:
            board.update(scope, "--remove-label", LABEL_HOLD)
            board.comment(scope, f"{HOLD_RELEASED}: {reason}".rstrip(": ") + who)
        return {"scope": scope, "held": False, "changed": has}
    if not reason.strip():
        raise MilestoneError("hold: --reason is required (what the user is asked)")
    if not has:
        board.update(scope, "--add-label", LABEL_HOLD)
    board.comment(scope, f"{HOLD}: {reason}{who}")
    return {"scope": scope, "held": True, "changed": not has}


def adopt(board, name: str, scope: str, commits: List[str], *, by: str) -> dict:
    """Record the user's approval to adopt ``commits`` (authored before the
    scope was assigned) as part of the worker's result. Without it
    :func:`integrate` holds such a result (claunch-60fzx: a worker adopted
    three commits from 23.8 into an 11-14 scope)."""
    _scope(board, name, scope)
    shas = [c.strip() for c in commits if c.strip()]
    bad = [c for c in shas if not re.fullmatch(r"[0-9a-f]{7,40}", c)]
    if not shas or bad:
        raise MilestoneError(f"adopt: commit SHAs (7-40 hex) required{': ' + ', '.join(bad) if bad else ''}")
    if not by.strip():
        raise MilestoneError("adopt: --by names the person who approved")
    board.comment(scope, f"{ADOPT_APPROVED}: {' '.join(shas)} (by {by})")
    return {"scope": scope, "adopted": shas, "by": by}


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


def _older_than_assignment(board, scope: str, worktree: str, head: str,
                           worker: str) -> List[str]:
    """The worker's own commits (``head..worker``) authored more than
    :data:`ASSIGN_SLACK` seconds before the scope's assignment and not
    approved by an ``ADOPT APPROVED`` comment. Empty when the board records
    no assignment time."""
    since = assigned_at(board, scope)
    if since is None:
        return []
    ok = adopted(board, scope)
    out = []
    for line in _git(worktree, "log", "--format=%H %at", f"{head}..{worker}").stdout.splitlines():
        sha, _, at = line.partition(" ")
        if at.strip().isdigit() and int(at) < since - ASSIGN_SLACK \
                and not any(sha.startswith(p) for p in ok):
            out.append(sha)
    return out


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
    reconcile request, a decision wait, a scheduler hold, or worker commits
    authored before the assignment that the user has not approved adopting
    -- nothing written) or ``stale`` (HEAD moved during the test -- nothing
    written; run it again)."""
    row = _scope(board, name, scope)
    labels = _labels(row)
    if row.get("status") == "closed":
        raise MilestoneError(f"{scope}: already closed")
    if partial or {LABEL_RECONCILE, LABEL_DECISION, LABEL_HOLD} & set(labels):
        why = ("a partial result is not merged" if partial else
               "a reconcile request is open" if LABEL_RECONCILE in labels else
               "it waits on a decision" if LABEL_DECISION in labels else
               "the scheduler holds it: a question to the user is open")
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
    old = _older_than_assignment(board, scope, worktree, head, worker_full)
    if old:
        return {"scope": scope, "result": "held", "older": old,
                "why": (f"{len(old)} commit(s) authored before the assignment "
                        f"({', '.join(c[:12] for c in old)}): adopting existing "
                        "commits needs the user's approval "
                        f"(claunch milestone adopt {scope} --commits ... --by <user>)")}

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
