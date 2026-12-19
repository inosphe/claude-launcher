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
  as ``--parent`` and never ``--recursive``/``--epic``, and keeps the rows to
  the epic's direct children (bd's ``--parent`` returns descendants), so a
  grandchild (a worker's own sub-issue under a scope) is never handed out.
- :func:`assign` -- one ready scope to one worker, with a board comment.
- :func:`integrate` -- the merge: integration HEAD + the worker's result into
  a candidate, tested in a temporary worktree. Only a passing candidate moves
  the integration branch (fast-forward) and closes the scope, with the three
  SHAs (design base, worker result, merge) in a comment. A failing one leaves
  the ref and the scope as they were.
- :func:`record_failure`, :func:`mark_decision`, :func:`hold`, :func:`adopt`,
  :func:`request_confirm` -- the board writes around those.
- :func:`outside` -- a worker's edit of a file its packet's allowlist does not
  name: recorded and allowed when no excluded glob and no other in-progress
  scope's allowlist covers it, refused (the scheduler holds) when one does
  (claunch-84jf1).

Two rules from the first real run (claunch-60fzx, gds6-szil.24.2) live here
and not in the workflow prose: a scope the scheduler has put on ``hold`` (a
question to the user about it is open) is never merged or closed, and a
worker result whose own commits were authored before the scope was assigned
is held until the user approves adopting them (``ADOPT APPROVED``).

The board is reached through ``claunch beads`` (:class:`CliBoard`); tests pass
a fake with the same methods.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from . import (commit_ref, lfs_push, planner_http, pool_setup, request_context, tls,
               workspec, workspec_import)

#: A scope whose design waits on a question only a person answers.
LABEL_DECISION = "decision-wait"
#: A scope with an open reconcile request: no merge or close until it clears.
LABEL_RECONCILE = "reconcile"
#: A scope the scheduler holds while a question to the user about it is open
#: (claunch-60fzx): no merge or close, and no assignment, until it is released.
LABEL_HOLD = "hold"
#: The human check's label (the import gives ``assignee: human`` this label).
LABEL_HUMAN = "human"
#: A scope whose worker published its result and waits for ``integrate``
#: (claunch-0d6c2, sched th-e8db67 m-42746270): attached by the worker's
#: ``claunch milestone publish`` (scope branches only), removed by
#: ``integrate`` whatever its answer (merged/failed/held/deferred, or a
#: refusal) except ``stale``. A worker waiting here is not stalled; the label
#: is in the milestone workflows' ``to_parent`` suppression, not in the
#: daemon's default labels.
LABEL_AWAITING_INTEGRATE = "awaiting-integrate"
#: A scope closed because gds6 moved its frame to another milestone (or out
#: of every milestone) -- claunch-zgrbz. It is not done work: :func:`is_scope`
#: leaves it out, so :func:`state`, :func:`check_request` and the Fleet rows
#: neither count it closed nor wait on it, and ``unlock revert`` /
#: ``reconcile`` reopen it. Its ``SCOPE MOVED`` comment records the new key.
LABEL_MOVED = "moved"
#: Failures of one scope (worker or merge candidate) before it is deferred.
DEFAULT_FAIL_LIMIT = 3
#: Scopes in progress at once on a first run.
DEFAULT_CONCURRENCY = 1

ASSIGNED = "MILESTONE ASSIGNED"
#: ``MILESTONE ASSIGNED: <worker> @ <host>`` -- a scope run on another host
#: (claunch-u5ql1); no ``@`` is the scheduler's own machine.
_ASSIGNED_HOST = re.compile(r"^MILESTONE ASSIGNED: \S+ @ ([A-Za-z0-9][A-Za-z0-9._-]*)")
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
#: A worker's record of files it edits outside its packet's allowlist
#: (claunch-84jf1): ``OUTSIDE ALLOWLIST: <path>, ... — <reason>``.
OUTSIDE = "OUTSIDE ALLOWLIST"
#: A direct scope's result changed files outside its allowlist and integrate
#: let it through (claunch-5yo74); only a record, nothing reads it back.
OUTSIDE_WARNING = "OUTSIDE WARNING"
#: The scope run's design comment (``DESIGN <run> @ <base>``); its ``허용 파일:``
#: lines, copied from the packet, are the scope's allowlist.
DESIGN = "DESIGN "
#: The ``허용 파일:`` line anywhere in a line (claunch-qx50h): at the head, after
#: a ``W1 … —`` prefix, or behind a bullet or quote mark. The group is the rest
#: of that line.
_ALLOW_LINE = re.compile(r"허용 파일\s*:\s*(.*)$", re.M)
#: Seconds a worker commit may be authored before its scope's assignment and
#: still count as made for it (the board's clock and git's are one machine's,
#: rounded to the second).
ASSIGN_SLACK = 60
#: Comment prefixes that count toward a scope's failure limit. An
#: unreachable planner is counted apart and never defers a scope.
COUNTED_FAILURES = (CANDIDATE_FAILED, SCOPE_FAILED)
#: A verify item that failed its play check (claunch-hj97k.1): recorded on the
#: scope it was merged from, never counted toward the defer limit -- the scope
#: is merged and closed, and the fix goes to a follow-up direct scope.
PLAY_FAILED = "PLAY FAILED"
FAILURE_KINDS = {"candidate": CANDIDATE_FAILED, "worker": SCOPE_FAILED,
                 "unreachable": UNREACHABLE, "play": PLAY_FAILED}
#: The kinds that count toward a scope's failure limit and can defer it.
COUNTED_KINDS = ("candidate", "worker")
#: One counted failure taken back (claunch-7rmck): ``FAILURE RETRACTED by
#: <who>: <why>``. Each one takes one off the count, never below zero.
FAILURE_RETRACTED = "FAILURE RETRACTED"
#: A candidate test that failed on the integration branch's HEAD as well
#: (claunch-7rmck): the cause is the repository's environment or the branch,
#: not the scope, so it is recorded on the scope uncounted and once per HEAD
#: on the epic.
CANDIDATE_BASE_FAILED = "CANDIDATE BASE FAILED"
INTEGRATION_BASE_FAILED = "INTEGRATION BASE FAILED"
#: The candidate checkout could not be made: the repository's worktree create
#: hook failed (claunch-7rmck). Recorded on the scope, uncounted.
CANDIDATE_SETUP_FAILED = "CANDIDATE SETUP FAILED"
#: ``MERGE CANDIDATE FAILED: @ <head> + <worker>`` -- the candidate a failure
#: is about. The same candidate failing again counts once (claunch-7rmck).
_CANDIDATE_KEY = re.compile(r"^" + re.escape(CANDIDATE_FAILED)
                            + r":\s*@\s*([0-9a-f]{7,40})\s*\+\s*([0-9a-f]{7,40})")


def count_failures(texts: List[str]) -> Dict[str, int]:
    """A scope's failure counts from its comment texts: ``counted`` (toward
    the defer limit), ``unreachable``, ``repeated`` (a candidate failure on a
    head+worker pair already counted, not counted again) and ``retracted``
    (FAILURE RETRACTED comments that took one off)."""
    seen: set = set()
    counted = repeated = retracted = 0
    for t in texts:
        if t.startswith(COUNTED_FAILURES):
            m = _CANDIDATE_KEY.match(t)
            if m:
                key = (m.group(1)[:12], m.group(2)[:12])
                if key in seen:
                    repeated += 1
                    continue
                seen.add(key)
            counted += 1
        elif t.startswith(FAILURE_RETRACTED) and counted > 0:
            counted -= 1
            retracted += 1
    return {"counted": counted,
            "unreachable": sum(t.startswith(UNREACHABLE) for t in texts),
            "play": sum(t.startswith(PLAY_FAILED) for t in texts),
            "repeated": repeated, "retracted": retracted}


class MilestoneError(Exception):
    """A step that cannot run: no epic, a scope that is not one, a dirty or
    misplaced integration worktree."""


def epic_ref(name: str) -> str:
    return f"spec:{name}:{workspec.MILESTONE_KEY}"


#: bd's ``ready`` limit when none is given (``bd ready --help``: "default
#: 100"). A board host on code from before claunch-thulc still answers with it.
READY_DEFAULT_LIMIT = 100
#: The warning a ready answer that may be cut carries (claunch-thulc): a board
#: host on older code answered exactly :data:`READY_DEFAULT_LIMIT` rows.
READY_CUT_WARNING = "호스트 갱신 필요(ready 100건 잘림)"


def ready_args(epic: str) -> List[str]:
    """The fixed ready query. Direct children only: no ``--recursive``, no
    ``--epic`` (``docs/milestone.md``). Every row (``--limit 0``,
    claunch-thulc): bd's default limit of 100 cut sz-m1's ready set and the
    scopes past the hundredth read as blocked."""
    return ["ready", "--parent", epic, "--unassigned", "--type", "task",
            "--sort", "priority", "--limit", "0"]


# --------------------------------------------------------------------------- #
# the board
# --------------------------------------------------------------------------- #

def _rows(data) -> List[dict]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        # ``issues`` is bd's envelope; ``items`` is the relay's, which a
        # board beads.remote sends to another machine answers with
        # (claunch-o6vb1/9t9bt).
        rows = data.get("issues") or data.get("items") or []
        return [r for r in rows if isinstance(r, dict)]
    return []


#: From how many ids :meth:`_Snapshot.prefetch` reads the whole board with one
#: export instead of chunked ``show`` calls (claunch-nczcp). Measured on this
#: machine's largest board (claunch, 2090 issues, 2026-12-11): the export was
#: 2.92 s, ``show`` of 2/10/50/100 ids 1.36/1.63/3.49/7.45 s -- even at about
#: 38 ids. A smaller board's export is cheaper, so the bound only errs on the
#: side of the ``show`` it replaced.
EXPORT_MIN_IDS = 40

#: The date ``show --brief-deps`` gives every row it nests (bd 1.3.4): the
#: brief rows carry no timestamps of their own.
_BRIEF_DATE = "0001-01-01T00:00:00Z"

#: Issue types ``bd export`` writes and ``list --all`` leaves out (bd 1.3.4,
#: measured on an empty board in review of claunch-nczcp): a gate is in the
#: export and not in the list, so a label read over the export would add it.
_LIST_HIDDEN_TYPES = frozenset({"gate"})


def _brief(row: dict, iid: str, kind: str) -> dict:
    """One nested row as ``show --brief-deps`` writes it: the other issue's
    id, title, status, priority and type, and the dependency's type."""
    return {"id": iid, "title": row.get("title"), "status": row.get("status"),
            "priority": row.get("priority"), "issue_type": row.get("issue_type"),
            "created_at": _BRIEF_DATE, "updated_at": _BRIEF_DATE, "dependency_type": kind}


def show_rows_from_export(rows: List[dict]) -> Tuple[List[dict], Dict[str, dict]]:
    """The rows of one ``bd export`` as the board's two reads answer them:
    the ``list`` rows (the export's own, less its ``_type``) and ``{id:
    row}`` as ``show --include-dependents --brief-deps --include-comments``
    answers each (claunch-nczcp).

    The export carries each issue with its labels, comments and the
    dependencies it holds, as ``{issue_id, depends_on_id, type}``; its
    ``dependency_count``/``dependent_count`` are written as 0. A ``show``
    row has the dependencies as brief rows of the other issue, the issues
    that depend on it (``dependents``, the same edges read the other way),
    both counts, and ``parent`` (the parent-child dependency). ``revision``
    is not in the export and no milestone read uses it, so it is left out;
    neither are an epic's ``epic_total_children``/``epic_closed_children``/
    ``epic_closeable``, which no reader uses either. The dependencies keep
    the export's order: the order ``show`` gives them follows no field of
    the rows (measured on 34 rows of this repository's board), and only the
    order of a move's ``dep remove`` steps reads it.

    The export and the board's other reads do not hold the same issues
    (bd 1.3.4): the export leaves out a message (wisp) that ``show`` still
    lists as a dependency, and writes a gate that ``list --all`` leaves out.
    So a row with a dependency on a local issue the export does not hold is
    not answered here -- it is left out of the second map, and the caller
    reads it with ``show`` -- and the ``list`` rows leave out the types in
    :data:`_LIST_HIDDEN_TYPES`. An issue the export leaves out that depends
    on another is not seen at all: that one's ``dependents`` may lack it."""
    exported: List[dict] = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("id") or r.get("_type", "issue") != "issue":
            continue
        row = dict(r)
        row.pop("_type", None)
        exported.append(row)
    listed = [r for r in exported if r.get("issue_type") not in _LIST_HIDDEN_TYPES]
    by_id = {str(r["id"]): r for r in exported}
    # ``show`` lists the dependents in the order those issues were
    # created (bd 1.3.4); the id breaks a tie.
    held: Dict[str, List[Tuple[str, str, dict]]] = {}
    for r in exported:
        for d in r.get("dependencies") or []:
            if isinstance(d, dict) and d.get("depends_on_id"):
                held.setdefault(str(d["depends_on_id"]), []).append(
                    (str(r.get("created_at") or ""), str(r["id"]),
                     _brief(r, str(r["id"]), str(d.get("type") or ""))))
    shown: Dict[str, dict] = {}
    for iid, r in by_id.items():
        deps, parent, edges, unseen = [], None, 0, False
        for d in r.get("dependencies") or []:
            if not isinstance(d, dict) or not d.get("depends_on_id"):
                continue
            edges += 1
            other, kind = str(d["depends_on_id"]), str(d.get("type") or "")
            if other not in by_id:
                # ``show`` joins each edge to the issue it names and leaves
                # out one the board does not hold (``external:<project>:...``,
                # measured with bd 1.3.4) from the list -- its count still
                # counts it. A local id the export left out is one the board
                # does hold: ``show`` lists it, so this row is not answered.
                if not other.startswith("external:"):
                    unseen = True
                continue
            deps.append(_brief(by_id[other], other, kind))
            if kind == "parent-child" and parent is None:
                parent = other
        if unseen:
            continue
        dependents =[b for _at, _id, b in sorted(held.get(iid, []), key=lambda t: t[:2])]
        row = {**r, "dependencies": deps, "dependency_count": edges,
               "dependent_count": len(dependents)}
        if dependents:
            row["dependents"] = dependents
        if not deps:
            row.pop("dependencies")
        if parent is not None:
            row["parent"] = parent
        shown[iid] = row
    return listed, shown


class _Snapshot:
    """A board's reads, each queried once, for the span of one public call.

    A scheduler step asks the same three questions several times: an epic's
    ``list --label spec:<name>`` and ``show --include-dependents`` are read by
    :func:`find_epic` and again by :func:`children`, and :func:`state` reaches
    both twice more through :func:`clerk_checks`. Every read is a process and
    a board query, so over a network board the repeat is the whole cost.

    The board cannot change while one call is reading it (the entries that
    take a snapshot -- :func:`state`, :func:`scope_rows`, and the checks
    :func:`assign` makes before it writes -- are read-only), so the repeat
    answers are the same. Writes are not cached and are not expected here: a
    snapshot's life ends at the first write of its call. It is never kept
    beyond that call -- not on the board, not on the module -- because a
    cached read that outlives the write it should see is a stale answer
    (claunch-cc1j6).

    Rows are shared between the readers of one call, as the helpers already
    treat them (they read fields and build new lists).
    """

    def __init__(self, board) -> None:
        self._board = board
        self._memo: Dict[tuple, object] = {}
        # The board's rows from one export (:meth:`load_board`): None until
        # tried, [] when the board has no export or it failed.
        self._listed: Optional[List[dict]] = None

    def _once(self, key: tuple, read, *args):
        if key not in self._memo:
            self._memo[key] = read(*args)
        return self._memo[key]

    def load_board(self) -> bool:
        """Read the whole board with one export (:meth:`CliBoard.export_rows`)
        and answer every later ``show`` and ``list_label`` of this snapshot
        from it (claunch-nczcp). The Fleet status read asks for the epic, its
        planner, every scope and the state checks of one milestone: one
        export of a 261-issue board was 1.8 s where three bulk ``show`` calls
        of its 255 scopes were 30.5 s. Tried once per snapshot; False (and
        the reads go to the board as before) when the board has no export or
        it failed -- a board ``beads.remote`` hosts refuses ``export``."""
        if self._listed is not None:
            return bool(self._listed)
        self._listed = []
        many = getattr(self._board, "export_rows", None)
        if not callable(many):
            return False
        try:
            listed, shown = many()
        except MilestoneError:
            return False
        for iid, row in shown.items():
            self._memo.setdefault(("show", iid), row)
        self._listed = listed
        return bool(listed)

    def list_label(self, label: str) -> List[dict]:
        if self._listed:
            # ``list --all --limit 0 --label <label>`` over the export's rows:
            # the same ids and fields as the board's own list (claunch-nczcp).
            return self._once(("list_label", label), lambda: [
                r for r in self._listed if label in (r.get("labels") or [])])
        return self._once(("list_label", label), self._board.list_label, label)

    def show(self, issue: str) -> dict:
        return self._once(("show", issue), self._board.show, issue)

    def ready(self, epic: str) -> List[dict]:
        return self._once(("ready", epic), self._board.ready, epic)

    def ready_cut(self, epic: str) -> str:
        """The warning of a ready answer for ``epic`` that may be cut
        (:data:`READY_CUT_WARNING`); ``""`` when it is whole or the board
        cannot say."""
        self.ready(epic)
        fn = getattr(self._board, "ready_cut", None)
        return str(fn(epic) or "") if callable(fn) else ""

    def prefetch(self, issues) -> None:
        """Read the ``show`` of every issue in ``issues`` not yet asked, in as
        few board calls as the board allows (``show_many``), so a loop that
        then asks :meth:`show` per issue answers from the memo.

        A per-issue ``show`` is a process and a board query; a milestone of
        thirty scopes asked one by one held a daemon worker for over twenty
        minutes (claunch-44l5z). A board without ``show_many``, or a bulk read
        that fails, leaves the memo as it was: the loop's own ``show`` calls
        then read each issue as before and raise what they raise.

        From :data:`EXPORT_MIN_IDS` ids on, one export of the whole board
        (:meth:`load_board`) is cheaper than the chunked ``show`` and is
        tried first (claunch-nczcp); fewer ids -- the scheduler's and the
        unlock's usual reads -- keep the bulk ``show``."""
        want = [i for i in dict.fromkeys(str(x) for x in issues if x)
                if ("show", i) not in self._memo]
        if len(want) >= EXPORT_MIN_IDS and self.load_board():
            want = [i for i in want if ("show", i) not in self._memo]
        many = getattr(self._board, "show_many", None)
        if len(want) < 2 or not callable(many):
            return
        try:
            got = many(want)
        except MilestoneError:
            return
        for i in want:
            row = got.get(i) if isinstance(got, dict) else None
            if isinstance(row, dict):
                self._memo[("show", i)] = row

    def __getattr__(self, name):
        # Everything else -- the writes included -- is the board's own.
        return getattr(self._board, name)


def _snapshot(board):
    """``board`` with one call's reads memoized; a snapshot is reused as is,
    so an entry that calls another (``assign`` -> ``state``) shares one."""
    return board if isinstance(board, _Snapshot) else _Snapshot(board)


def _prefetch(board, issues) -> None:
    """:meth:`_Snapshot.prefetch` when ``board`` has it; nothing otherwise
    (a plain board answers each ``show`` as it is asked)."""
    fn = getattr(board, "prefetch", None)
    if callable(fn):
        fn(issues)


#: How much of a failed ``claunch beads`` output an error message carries
#: (claunch-khksb): the message travels into board comments and thread
#: notices, so each line and the whole detail are bounded.
BEADS_FAILURE_LINES = 5
BEADS_FAILURE_LINE_CHARS = 200
BEADS_FAILURE_CHARS = 1000


def _beads_detail(text: str) -> str:
    """The tail of a failed ``claunch beads`` output for its error message:
    the last :data:`BEADS_FAILURE_LINES` lines, each clipped to
    :data:`BEADS_FAILURE_LINE_CHARS`, the whole clipped to
    :data:`BEADS_FAILURE_CHARS` from the end (the end says why it died)."""
    kept = []
    for line in (text or "").strip().splitlines()[-BEADS_FAILURE_LINES:]:
        kept.append(line if len(line) <= BEADS_FAILURE_LINE_CHARS
                    else line[:BEADS_FAILURE_LINE_CHARS - 1] + "…")
    return "\n".join(kept)[-BEADS_FAILURE_CHARS:]


def _beads_failure(sub: str, proc) -> str:
    """Why a ``claunch beads`` call failed (claunch-khksb): always the exit
    code -- a process killed under memory pressure leaves stderr and stdout
    empty, and ``failed: `` alone said nothing. ``rc < 0`` is the POSIX
    signal that killed it; a Windows NTSTATUS code (0xC000013A and the like)
    is printed in hex. The detail is the stderr tail, or the stdout tail
    when stderr is empty, or nothing when both are."""
    rc = proc.returncode
    if rc < 0:
        code = f"exit {rc}, signal {-rc}"
    elif rc >= 0xC0000000:
        code = f"exit 0x{rc:08X}"
    else:
        code = f"exit {rc}"
    detail = _beads_detail(proc.stderr) or _beads_detail(proc.stdout)
    return f"claunch beads {sub} failed ({code})" + (f": {detail}" if detail else "")


class CliBoard:
    """The board through ``claunch beads`` in ``cwd`` (the repository whose
    board holds the milestone; a worktree resolves to its root's board)."""

    def __init__(self, cwd: Optional[str] = None) -> None:
        self.cwd = cwd or request_context.cwd()
        self._repo: Optional[str] = None

    def repo_dir(self) -> str:
        """The code repository of the milestone (claunch-2qae0): the root
        checkout of the repository that holds this board -- the workspace's
        registered directory, also from inside one of its worktrees. The
        directory itself when it is in no repository."""
        if self._repo is None:
            from .worktree import repo_root
            root = repo_root(self.cwd)
            self._repo = str(root) if root is not None else self.cwd
        return self._repo

    def run(self, args: List[str]):
        proc = subprocess.run(
            [sys.executable, "-m", "claude_launcher.cli", "beads", *args, "--json"],
            cwd=self.cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False)
        if proc.returncode != 0:
            raise MilestoneError(_beads_failure(args[0], proc))
        try:
            return json.loads(proc.stdout) if proc.stdout.strip() else None
        except ValueError:
            return None

    def list_label(self, label: str) -> List[dict]:
        return _rows(self.run(["list", "--all", "--limit", "0", "--label", label]))

    #: What :meth:`show` asks for beyond the row. ``bd`` (1.3.4, the binary
    #: ``claunch beads`` runs since 2a8e32ef6) answers ``show --json``
    #: without ``dependents`` or ``comments`` unless asked; ``br`` carried
    #: both by default. :func:`children` reads the first and every comment
    #: check (``request_confirm``, ``scope_rows``, the review markers) the
    #: second, so without these the board's milestone reads 0 scopes and
    #: ``next=done`` (claunch-wlf4x). ``--brief-deps`` keeps the dependents
    #: to their rows.
    SHOW_FLAGS = ("--include-dependents", "--brief-deps", "--include-comments")

    def show(self, issue: str) -> dict:
        data = self.run(["show", issue, *self.SHOW_FLAGS])
        if isinstance(data, list):
            data = data[0] if data else None
        if not isinstance(data, dict):
            raise MilestoneError(f"{issue}: not on the board")
        return data

    #: How many issues one bulk ``show`` names (:meth:`show_many`). Bounded
    #: so the command line stays far under the Windows limit (32,767 chars).
    SHOW_MANY_CHUNK = 100

    def show_many(self, issues: List[str]) -> Dict[str, dict]:
        """``{id: row}`` for ``issues``, the same rows :meth:`show` answers,
        read with one ``show`` per :data:`SHOW_MANY_CHUNK` ids instead of one
        per issue (claunch-44l5z). An id the board does not answer for is
        absent from the result; a failed call raises :class:`MilestoneError`."""
        ids = list(dict.fromkeys(str(i) for i in issues if i))
        out: Dict[str, dict] = {}
        for at in range(0, len(ids), self.SHOW_MANY_CHUNK):
            data = self.run(["show", *ids[at:at + self.SHOW_MANY_CHUNK], *self.SHOW_FLAGS])
            rows = [data] if isinstance(data, dict) and data.get("id") else _rows(data)
            for row in rows:
                if row.get("id"):
                    out[str(row["id"])] = row
        return out

    def export_rows(self) -> Tuple[List[dict], Dict[str, dict]]:
        """The whole board from one ``export -o <file>`` (the only export
        shape the board call policy allows, ``cli_beads``), as the ``list``
        rows and the ``show`` rows :func:`show_rows_from_export` makes of it
        (claunch-nczcp). The file is a fresh temporary one under the
        session's scratch directory when there is one, and is removed
        whatever happened. A failed export raises :class:`MilestoneError`."""
        where = request_context.getenv("CLAUNCH_SCRATCH") or None
        if where and not os.path.isdir(where):
            where = None
        fd, name = tempfile.mkstemp(prefix="milestone-export-", suffix=".jsonl", dir=where)
        os.close(fd)
        try:
            self.run(["export", "-o", name])
            rows = []
            with open(name, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError as exc:
            raise MilestoneError(f"claunch beads export: {exc}") from exc
        finally:
            try:
                os.unlink(name)
            except OSError:
                pass
        if not rows:
            raise MilestoneError("claunch beads export wrote no issues")
        return show_rows_from_export(rows)

    def ready(self, epic: str) -> List[dict]:
        data = self.run(ready_args(epic))
        # A board host on older code answers at most 100 rows; the daemon
        # marks that answer ``truncated`` (daemon.beads _ready_parent).
        cut = self.__dict__.setdefault("_ready_cut", {})
        if isinstance(data, dict) and data.get("truncated"):
            cut[epic] = str(data.get("warning") or READY_CUT_WARNING)
        else:
            cut.pop(epic, None)
        return _rows(data)

    def ready_cut(self, epic: str) -> str:
        return self.__dict__.get("_ready_cut", {}).get(epic, "")

    def update(self, issue: str, *args: str) -> None:
        self.run(["update", issue, *args])

    def comment(self, issue: str, text: str) -> None:
        self.run(["comments", "add", issue, text])

    def close(self, issue: str, reason: str) -> None:
        self.run(["close", issue, "--reason", reason])

    def defer(self, issue: str) -> None:
        self.run(["defer", issue])

    def create(self, title: str, *, parent: str, labels: List[str], description: str,
               type: str = "task") -> str:
        """A new issue under ``parent``; answers its id."""
        data = self.run(["create", title, "--type", type, "--parent", parent,
                         "--labels", ",".join(labels), "--description", description])
        if isinstance(data, list):
            data = data[0] if data else None
        iid = str((data or {}).get("id") or "") if isinstance(data, dict) else ""
        if not iid:
            raise MilestoneError(f"claunch beads create {title!r}: no id in the answer")
        return iid

    def dep_add(self, issue: str, blocker: str, kind: str = "blocks") -> None:
        """``issue`` waits on ``blocker`` (a blocks dependency); ``kind``
        ``supersedes`` records that ``issue`` replaces ``blocker``
        (claunch-zgrbz: a scope's issue in the milestone it moved to)."""
        self.run(["dep", "add", issue, blocker, "-t", kind])

    def dep_remove(self, issue: str, blocker: str) -> None:
        """``issue`` no longer waits on ``blocker`` (claunch-6m94o: a scope
        that left the milestone, or a reverted move-after)."""
        self.run(["dep", "remove", issue, blocker])

    def reopen(self, issue: str) -> None:
        """A closed issue open again (claunch-6m94o: a reverted defer).
        ``update --status open``: ``reopen`` is not on the board call allow
        list (cli_beads.BOARD_CALL_ALLOWED)."""
        self.run(["update", issue, "--status", "open"])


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
    copy, ``## 계획 도구 연결``), with ``repo`` set to the board's own
    repository (claunch-2qae0): the code repository is the workspace the
    milestone's board lives in, not a path the spec names. A recorded
    ``repo`` (a spec from before the change) is not read. A board that
    names no repository (``repo_dir``) keeps the recorded value."""
    return _planner_from(board, epic, board.show(epic))


def _planner_from(board, epic: str, shown: dict) -> dict:
    """:func:`planner_of` from a ``show`` of the epic already read."""
    rec = workspec_import.recorded_planner(shown.get("description") or "")
    if not isinstance(rec, dict):
        raise MilestoneError(f"{epic}: the epic records no readable planner block")
    where = getattr(board, "repo_dir", None)
    repo = where() if callable(where) else ""
    if repo:
        rec["repo"] = repo
    return rec


#: The planner fields a person may change on the epic (claunch-dwwyx): the
#: work values a Fleet launch shows and never takes as input. The connection
#: identity (``format``, ``kind``, ``workspace``, ``project``, ``milestone``)
#: is the import's and is not edited here.
PLANNER_EDITABLE = ("candidate_test", "command", "server",
                    "base_branch", "integration_branch", "landing", "build_command",
                    "remote", "excluded_globs", "shared_globs", "play_check_command",
                    "deferred_build", "hold_merges", "deferred_build_checkout")
PLANNER_CHANGED = "PLANNER CHANGED"
#: The planner keys that hold a glob list: ``--add`` appends to them.
PLANNER_LISTS = ("excluded_globs", "shared_globs")
#: The planner keys that are true or false.
PLANNER_FLAGS = ("deferred_build", "hold_merges")


def _flag_value(value) -> Optional[bool]:
    """A planner flag as a bool; None when it is neither true nor false."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("true", "yes", "on", "1"):
        return True
    if text in ("false", "no", "off", "0"):
        return False
    return None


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


def set_planner(board, name: str, changes: Dict[str, str], *, by: str,
                add: Optional[Dict[str, str]] = None, why: str = "",
                discretion: bool = False) -> dict:
    """Change work values in the epic's recorded planner block and leave a
    board comment that says so (claunch-dwwyx, requirement 6: a one-off
    test command is an edit of the epic, not a Fleet input). Every key must
    be one of :data:`PLANNER_EDITABLE` and every value non-empty. A value
    equal to the recorded one changes nothing. Answers ``{epic, changed:
    [{key, old, new}]}``; ``changed`` empty means the board was not written.

    The import compares the planner block on a rerun and refuses one that
    differs (``workspec_import`` preflight), so an edit made here is seen,
    named, by the next import of the same spec -- except an
    ``excluded_globs``/``shared_globs`` the spec does not set
    (``fleet_defaults.comparable``, claunch-id8j9).

    ``add`` appends globs to a :data:`PLANNER_LISTS` key instead of
    replacing it (claunch-id8j9: the scheduler adds one registration file to
    ``shared_globs`` without retyping the list); a glob already there is not
    added twice. ``why`` goes on the comment; ``discretion`` marks a change
    the scheduler made on its own rule, which the comment says."""
    add = {k: v for k, v in (add or {}).items()}
    bad_add = sorted(set(add) - set(PLANNER_LISTS))
    if bad_add:
        raise MilestoneError(f"planner: --add takes {', '.join(PLANNER_LISTS)}; "
                             f"not {', '.join(bad_add)}")
    both = sorted(set(add) & set(changes))
    if both:
        raise MilestoneError(f"planner: {', '.join(both)} is both set and added")
    if discretion and not str(why or "").strip():
        raise MilestoneError("planner: a discretionary change names its grounds (--why)")
    bad = sorted(set(changes) - set(PLANNER_EDITABLE))
    if bad:
        raise MilestoneError(f"planner: {', '.join(bad)} cannot be changed here; "
                             f"one of {', '.join(PLANNER_EDITABLE)}")
    empty = sorted(k for k, v in {**changes, **add}.items() if not str(v or "").strip())
    if empty:
        raise MilestoneError(f"planner: an empty value for {', '.join(empty)}")
    flags = sorted(k for k in PLANNER_FLAGS if k in changes
                   and _flag_value(changes[k]) is None)
    if flags:
        raise MilestoneError(f"planner: {', '.join(flags)} is true or false")
    if "landing" in changes and str(changes["landing"]).strip() not in LANDING_MODES:
        raise MilestoneError(f"planner: landing is one of {', '.join(LANDING_MODES)}")
    if not str(by or "").strip():
        raise MilestoneError("planner: --by names who changed it (it goes on the board)")
    epic = find_epic(board, name)
    body = board.show(epic["id"]).get("description") or ""
    current = workspec_import.recorded_planner(body)
    if not isinstance(current, dict):
        raise MilestoneError(f"{epic['id']}: the epic records no readable planner block")
    changes = dict(changes)
    for key, value in add.items():
        have = _planner_globs(current.get(key))
        more = [g for g in _split(value) if g not in have]
        if more:
            changes[key] = ", ".join(have + more)
    changed = [{"key": k, "old": str(current.get(k) or ""), "new": str(v).strip()}
               for k, v in changes.items() if str(current.get(k) or "") != str(v).strip()]
    if not changed:
        return {"epic": epic["id"], "changed": []}
    new = dict(current)
    for c in changed:
        new[c["key"]] = c["new"]
    board.update(epic["id"], "--description", _replace_section(
        body, workspec_import.PLANNER_HEADING, workspec_import.planner_block(new)))
    mark = " (discretion)" if discretion else ""
    grounds = f" 근거: {why.strip()}." if str(why or "").strip() else ""
    lists_only = all(c["key"] in PLANNER_LISTS for c in changed)
    board.comment(epic["id"], f"{PLANNER_CHANGED} by {by.strip()}{mark}: " + "; ".join(
        f"{c['key']}: {c['old']!r} -> {c['new']!r}" for c in changed) + "." + grounds
        + (" 명세가 이 키를 정하지 않으면 다시 import 해도 거절되지 않는다(claunch-id8j9)."
           if lists_only else
           " 같은 명세를 다시 import 하면 import 가 이 차이를 이유로 거절한다 — "
           "명세 쪽을 같은 값으로 고치거나 이 값을 되돌린 뒤 import 한다."))
    return {"epic": epic["id"], "changed": changed}


def children(board, name: str, epic: str, *, shown: Optional[dict] = None) -> List[dict]:
    """The epic's direct children (parent-child dependents), as list rows
    (labels, assignee, status, type). ``shown``, a dict, receives the epic's
    ``show`` so a caller reads its planner without a second board call."""
    seen = board.show(epic)
    if shown is not None:
        shown.update(seen)
    direct = {d.get("id") for d in seen.get("dependents") or []
              if d.get("dependency_type") == "parent-child"}
    return [r for r in board.list_label(f"spec:{name}") if r.get("id") in direct]


def _labels(row: dict) -> List[str]:
    return list(row.get("labels") or [])


def is_check(row: dict) -> bool:
    return row.get("issue_type") == "chore" and LABEL_HUMAN in _labels(row)


def is_scope(row: dict) -> bool:
    """A scope of the milestone: a task child, not the human check, and not
    one that moved to another milestone (:func:`is_moved`)."""
    return (row.get("issue_type") == "task" and LABEL_HUMAN not in _labels(row)
            and LABEL_MOVED not in _labels(row))


def is_moved(row: dict) -> bool:
    """A task child closed because its frame moved to another milestone or
    out (claunch-zgrbz): not counted as a scope, not done work."""
    return (row.get("issue_type") == "task" and LABEL_HUMAN not in _labels(row)
            and LABEL_MOVED in _labels(row))


# --------------------------------------------------------------------------- #
# the milestone clerk's check records (claunch-bf53p / gds6-o6zf.4)
# --------------------------------------------------------------------------- #
#
# The clerk session reads a scope's design against the milestone and records a
# verdict per scope in the gds6 DB (CONTRACT clerk-check-results v2). The
# scheduler never talks to the clerk: it reads those records over one GET and
# gates assignment on them. Every kind but ``pass`` holds assignment; a server
# it cannot reach is GDS6 UNREACHABLE and holds nothing (it is not a scope
# failure, and one outage must not stop every milestone).

CLERK_PASS = "pass"
#: Flags opened after the record: the record still says pass, the live count
#: does not (state is built from the last record only).
CLERK_OPEN_FLAGS_NOW = "open_flags_now"
#: The recorded verdict itself was reject.
CLERK_REJECTED = "rejected"
#: Checked, and some lines were held (artifact or ledger empty): waiting alone
#: does not clear it, so the card names the lines.
CLERK_HELD = "held"
#: ``check_pending`` with no record at all -- a different card from a hold.
CLERK_NEVER_CHECKED = "never_checked"
#: The record does not cover the plan revision or the design there now.
CLERK_STALE = "stale"
#: The answer is readable but carries no row for a framed scope: a record that
#: is not there is not a pass either, so it waits on its own card.
CLERK_NO_RECORD = "no_record"
#: The kinds that hold assignment, in the order the card reads them.
CLERK_WAITS = (CLERK_OPEN_FLAGS_NOW, CLERK_REJECTED, CLERK_HELD,
               CLERK_NEVER_CHECKED, CLERK_STALE, CLERK_NO_RECORD)
#: Why a scope waits on the clerk (claunch-rlta1, D2 s6451 m-3646f70f), read
#: off ``/api/clerk/pending`` beside the record: the server lists the frame in
#: ``blocked[]`` (it cannot check it -- the person's), the clerk has it queued
#: in ``harvest[]``/``recheck[]`` (its next record clears it), or neither while
#: the record is not a pass (the frame stopped in the design stage -- the
#: clerk has nothing to record until the design moves). A queue that could not
#: be read is ``unknown``: the reason is not guessed.
CLERK_REASON_SERVER = "server_blocked"
CLERK_REASON_CLERK = "clerk_pending"
CLERK_REASON_DESIGN = "design_stopped"
CLERK_REASON_UNKNOWN = "unknown"
CLERK_REASONS = (CLERK_REASON_SERVER, CLERK_REASON_CLERK, CLERK_REASON_DESIGN,
                 CLERK_REASON_UNKNOWN)
CLERK_REASON_WORDS = {CLERK_REASON_SERVER: "서버 막힘", CLERK_REASON_CLERK: "서기 대기",
                      CLERK_REASON_DESIGN: "설계 단계에서 멈춤",
                      CLERK_REASON_UNKNOWN: "사유 모름(대기열을 읽지 못함)"}
#: Seconds after which an open-flag wait with no newer record is raised to the
#: person (READER RULES addendum 3: a silently parked block is the failure).
CLERK_STALE_WAIT = 24 * 3600.0
#: The comment :func:`assign` leaves when it assigns a scope while the records
#: could not be read; the Fleet card says so from it.
CLERK_UNCHECKED = "CLERK UNCHECKED"
#: How the clerk session's state reads on a card, with what clears it.
CLERK_STATE_WORDS = {"active": "동작 중", "held": "held(쉼)",
                     "stopped": "stopped(사람이 멈춤)", "absent": "absent(세대 없음)",
                     "unknown": "상태 알 수 없음"}
#: What clears a held record (check_pending) and who does it (claunch-9xahu,
#: s6451 th-c3e992 m-f1e359bb): the held line names an artifact the design
#: does not mark, so a person re-designs the scope or has gds6 judge the
#: existing designs at once. No gds6 decision id is fixed on the card.
CLERK_HELD_UNLOCK = "그 범위를 다시 설계하거나 gds6 에서 기존 설계를 일괄 판정하면 풀린다(사람의 선택)"
CLERK_HELD_WHO = "사람(다시 설계 또는 gds6 일괄 판정) — 기다림이나 서기의 재확인만으로는 풀리지 않는다"
CLERK_STATE_NEXT = {"active": "서기가 스스로 다시 확인한다", "held": "깨우면 다음 확인을 한다",
                    "stopped": "사람이 마일스톤 화면에서 시작한다",
                    "absent": "사람이 다음 세대를 시작한다",
                    "unknown": "서기 상태를 읽지 못했다 — 사람이 확인한다"}
#: An open-flags wait past CLERK_STALE_WAIT with an active clerk (claunch-coz36):
#: the line already tells a person to act, so "it re-checks by itself" would
#: contradict it; this says the active clerk has not re-checked the scope.
CLERK_STALE_ACTIVE_NEXT = "그러나 24시간 넘게 이 범위를 다시 확인하지 않았다"
#: An active clerk that gds6 reports idle (live.idle, gds6-0qw1.83,
#: claunch-ep1q4): its state word, and the next step of a stale wait -- an
#: idle clerk does not pick the scope up on its own.
CLERK_IDLE_WORD = "동작 중(idle)"
CLERK_STALE_IDLE_NEXT = "사람이 서기를 깨우거나 다음 세대를 시작한다"


def _live_ratio(live: dict):
    """``live.context.ratio`` as a float in 0..1, or ``None`` (absent, not a
    number, a bool, or out of range)."""
    ctx = live.get("context") if isinstance(live, dict) else None
    ratio = ctx.get("ratio") if isinstance(ctx, dict) else None
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        return None
    ratio = float(ratio)
    return ratio if 0.0 <= ratio <= 1.0 else None


def _clerk_session(answer: dict) -> dict:
    """``{generation, state, session, error}`` from ``GET /api/clerk/session``.
    ``state``: active, held (the daemon holds it), stopped (a person stopped
    it), absent (no row -- no generation), or unknown (the answer itself could
    not be read, or the row is there but the live state was not: a card must
    not tell a person to start a new generation that already exists).
    ``idle``, ``context_ratio`` and ``last_activity_at`` are gds6's live
    fields (gds6-0qw1.83, claunch-ep1q4): ``False`` / ``None`` / ``""`` when
    the server does not send them."""
    if str(answer.get("state") or "") != "ok":
        return {"generation": 0, "state": "unknown", "session": "",
                "error": str(answer.get("error") or ""),
                "idle": False, "context_ratio": None, "last_activity_at": ""}
    body = answer.get("body") or {}
    row = body.get("row") if isinstance(body.get("row"), dict) else None
    live = body.get("live") if isinstance(body.get("live"), dict) else None
    if row is None:
        state = "absent"
    elif live and live.get("held"):
        state = "held"
    elif str(row.get("state") or "") == "stopped" or (live and live.get("paused")):
        state = "stopped"
    elif live is None:
        # The row (and its generation) exists; only the live read is missing
        # -- no claunch connection on that server, or the session lookup
        # threw. ``absent`` would name a generation that is not there.
        state = "unknown"
    else:
        state = "active"
    try:
        generation = int((row or {}).get("generation") or 0)
    except (TypeError, ValueError):
        generation = 0
    return {"generation": generation, "state": state,
            "session": str((row or {}).get("session") or ""),
            "error": str(body.get("error") or "") if state == "unknown" else "",
            "idle": bool(live) and live.get("idle") is True,
            "context_ratio": _live_ratio(live) if live else None,
            "last_activity_at": str((live or {}).get("last_activity_at") or "")}


def _read_clerk(planner: dict) -> dict:
    """The reads of this milestone's clerk: the records, the session and the
    queue (``pending``, claunch-rlta1)."""
    return {"results": planner_http.clerk_check_results(planner),
            "session": planner_http.clerk_session(planner),
            "pending": planner_http.clerk_pending(planner)}


def _frame_id(entry) -> str:
    """A queue entry's frame: a plain string, or a dict's ``frame_id``."""
    if isinstance(entry, dict):
        return str(entry.get("frame_id") or entry.get("scope") or "")
    return str(entry or "")


def _clerk_queue(answer) -> dict:
    """``{state, error, blocked: {frame: error}, queued: [frame]}`` of one
    ``/api/clerk/pending`` read (``{}`` or a failed read: state not ok)."""
    answer = answer if isinstance(answer, dict) else {}
    state = str(answer.get("state") or "unset")
    out = {"state": state, "error": str(answer.get("error") or ""), "blocked": {},
           "queued": []}
    body = answer.get("body") if state == "ok" else None
    if not isinstance(body, dict):
        if state == "ok":
            out["state"] = "refused"
        return out
    for entry in body.get("blocked") or []:
        frame = _frame_id(entry)
        if frame:
            out["blocked"][frame] = str(entry.get("error") or "") if isinstance(entry, dict) else ""
    for key in ("harvest", "recheck"):
        for entry in body.get(key) or []:
            frame = _frame_id(entry)
            if frame and frame not in out["queued"]:
                out["queued"].append(frame)
    return out


def clerk_reason(frame: str, queue: Optional[dict]) -> Tuple[str, str]:
    """``(reason, server error)`` of a waiting scope's frame (:data:`CLERK_REASONS`)."""
    q = queue if isinstance(queue, dict) else {}
    if str(q.get("state") or "") != "ok":
        return CLERK_REASON_UNKNOWN, ""
    if frame in (q.get("blocked") or {}):
        return CLERK_REASON_SERVER, str(q["blocked"][frame] or "")
    if frame in (q.get("queued") or []):
        return CLERK_REASON_CLERK, ""
    return CLERK_REASON_DESIGN, ""


def _clerk_kind(row: dict, plan_revision: int) -> str:
    """The kind one record leaves a scope in, first match wins: never checked,
    then stale (the plan revision or the design moved), then the live flag
    count, then the recorded verdict."""
    if row.get("checked_at") is None or row.get("plan_revision") is None:
        return CLERK_NEVER_CHECKED
    try:
        recorded = int(row.get("plan_revision"))
    except (TypeError, ValueError):
        return CLERK_NEVER_CHECKED
    if recorded != int(plan_revision):
        return CLERK_STALE
    if str(row.get("design_ref") or "") != str(row.get("current_design_ref") or ""):
        return CLERK_STALE
    if int(row.get("open_flags_now") or 0) > 0:
        return CLERK_OPEN_FLAGS_NOW
    state = str(row.get("state") or "")
    if state == "open_flags":
        return CLERK_REJECTED
    if state == "check_pending":
        return CLERK_HELD
    return CLERK_PASS


def _pass_markers(row: dict) -> List[dict]:
    """The record's ``pass_markers`` (gds6-0qw1.9.1, claunch-rlta1): the lines
    the clerk passed before any design job applied to the scope, each
    ``{line, reason}``. The key is there only when a marker is; the verdict
    stays a pass and assignment does not change -- the card marks it
    「설계 전 통과」. Read 2026-12-09 off shelter-zero M1: 218 of 224 rows,
    ``[{line: artifact_unprocessed, reason: 산출물 없음 — ...}]``."""
    out: List[dict] = []
    for m in row.get("pass_markers") or []:
        if isinstance(m, dict) and (m.get("line") or m.get("reason")):
            out.append({"line": str(m.get("line") or ""), "reason": str(m.get("reason") or "")})
    return out


def _clerk_item(kind: str, row: dict, plan_revision: int, clerk: dict,
                *, now: float) -> dict:
    """One scope's card line: what the record says, what clears it, and who
    that is."""
    flags = int(row.get("open_flags") or 0)
    flags_now = int(row.get("open_flags_now") or 0)
    fail_lines = [str(x) for x in (row.get("fail_lines") or [])]
    held_lines = [str(x) for x in (row.get("held_lines") or [])]
    recorded = row.get("plan_revision")
    stale_wait = False
    if kind == CLERK_NEVER_CHECKED:
        text = "서기 검사 전 — 아직 한 번도 확인하지 않았다"
        unlock = "서기의 첫 확인 기록"
    elif kind == CLERK_STALE:
        text = (f"확인 낡음 — 기록 판 r{recorded}/현재 r{plan_revision} · 설계 "
                f"{row.get('design_ref') or '없음'}/{row.get('current_design_ref') or '없음'}")
        unlock = "현재 판·설계로 서기가 다시 기록"
    elif kind == CLERK_OPEN_FLAGS_NOW:
        text = f"서기 재확인 대기 — 열린 짚기 {flags_now}건(기록 시점 {flags}건)"
        unlock = "서기가 다시 확인해 새 기록을 남겨야 풀린다"
        stamp = _when(row.get("checked_at"))
        if stamp is not None and now - stamp >= CLERK_STALE_WAIT:
            stale_wait = True
            text += " · 24시간 넘게 재확인 없음 — 사람: 서기를 깨우거나 다음 세대를 시작"
    elif kind == CLERK_REJECTED:
        text = "서기 확인 거절 — 실패 줄: " + (", ".join(fail_lines) or "-")
        unlock = "실패 줄을 고친 뒤 서기가 다시 기록"
    elif kind == CLERK_HELD:
        text = "서기 검사 보류 — 보류 줄: " + (", ".join(held_lines) or "-")
        unlock = CLERK_HELD_UNLOCK
    elif kind == CLERK_NO_RECORD:
        text = "서기 기록 없음 — 서버가 이 범위의 줄을 내지 않았다"
        unlock = "서기가 이 범위를 확인해 새 기록을 남겨야 풀린다(gds6 가 이 범위를 모르면 사람이 확인)"
    else:
        text = f"서기 통과 (판 r{plan_revision})"
        unlock = ""
    markers = _pass_markers(row)
    if kind == CLERK_PASS and markers:
        text = f"설계 전 통과 (판 r{plan_revision}) — " + "; ".join(
            m["reason"] or m["line"] for m in markers)
    session = clerk if isinstance(clerk, dict) else {}
    if kind == CLERK_HELD:
        # claunch-9xahu: a held line (artifact_unprocessed: no ``ui_needed``
        # mark on an older design) is not filled by waiting, and not by the
        # clerk on its own -- naming the clerk's state as the unlocker ("서기가
        # 스스로 다시 확인한다") contradicted the unlock line beside it.
        text += f" · 해제 주체: {CLERK_HELD_WHO}"
    elif kind != CLERK_PASS:
        who = CLERK_STATE_WORDS.get(str(session.get("state") or ""), str(session.get("state") or ""))
        gen = f"g{session['generation']}" if session.get("generation") else "세대 기록 없음"
        nxt = CLERK_STATE_NEXT.get(str(session.get("state") or ""), "")
        idle = session.get("state") == "active" and session.get("idle") is True
        if idle:
            who = CLERK_IDLE_WORD
        if stale_wait and session.get("state") == "active":
            nxt = CLERK_STALE_IDLE_NEXT if idle else CLERK_STALE_ACTIVE_NEXT
        ratio = session.get("context_ratio")
        if isinstance(ratio, float):
            who += f" · 맥락 {round(ratio * 100)}%"
        text += f" · 해제 주체: 서기 {gen}, 상태 {who}" + (f" — {nxt}" if nxt else "")
        if session.get("error"):
            text += f" · 서버: {session['error']}"
    return {"kind": kind, "wait": kind in CLERK_WAITS, "text": text, "unlock": unlock,
            "fail_lines": fail_lines, "held_lines": held_lines,
            "checked_at": row.get("checked_at") or "",
            "open_flags": flags, "open_flags_now": flags_now,
            "recorded_revision": recorded, "current_revision": int(plan_revision),
            "design_ref": row.get("design_ref") or "",
            "current_design_ref": row.get("current_design_ref") or "",
            "clerk_state": str(session.get("state") or ""),
            "clerk_idle": session.get("idle") is True,
            "clerk_context_ratio": session.get("context_ratio")
            if isinstance(session.get("context_ratio"), float) else None,
            "stale_wait": stale_wait, "pass_markers": markers}


def clerk_checks(board, name: str, *, read=None, now: Optional[float] = None) -> dict:
    """The clerk's check records of milestone ``name``, one item per scope.

    ``{state, error, plan_revision, clerk, scopes, counts}``: ``state`` is
    ``ok`` or the read's failure (``unreachable`` -- GDS6 UNREACHABLE, not a
    scope failure --, ``auth``, ``refused``, ``unset``); ``scopes`` maps a
    frame id to :func:`_clerk_item`'s dict. ``read(planner)`` replaces
    :func:`_read_clerk` in tests."""
    try:
        epic = find_epic(board, name)
        planner = planner_of(board, epic["id"])
    except MilestoneError as exc:
        # A milestone whose epic records no planner block (a hand-made epic,
        # a direct-only run) has no clerk records and nothing to gate on.
        return {"state": "unset", "error": str(exc), "plan_revision": 0,
                "clerk": {"generation": 0, "state": "unknown",
                          "session": "", "error": ""},
                "scopes": {}, "counts": {}}
    if str(planner.get("kind") or "") != "gds6" or not planner.get("server"):
        return {"state": "unset", "error": "planner 가 gds6 이 아니거나 server 가 없다",
                "plan_revision": 0, "clerk": {"generation": 0, "state": "unknown",
                                              "session": "", "error": ""},
                "scopes": {}, "counts": {}}
    got = (read or _read_clerk)(planner)
    results = got.get("results") or {}
    out: dict = {"state": str(results.get("state") or ""),
                 "error": str(results.get("error") or ""), "plan_revision": 0,
                 "clerk": _clerk_session(got.get("session") or {}),
                 "queue": _clerk_queue(got.get("pending")),
                 "scopes": {}, "counts": {}}
    if out["state"] != "ok":
        return out
    body = results.get("body") or {}
    try:
        plan_revision = int(body.get("plan_revision") or 0)
    except (TypeError, ValueError):
        plan_revision = 0
    out["plan_revision"] = plan_revision
    clock = (now if now is not None else time.time())
    for row in body.get("scopes") or []:
        if not isinstance(row, dict):
            continue
        frame = str(row.get("frame_id") or row.get("subject_id") or "")
        if not frame:
            continue
        item = _clerk_item(_clerk_kind(row, plan_revision), row, plan_revision,
                           out["clerk"], now=clock)
        out["scopes"][frame] = item
        out["counts"][item["kind"]] = out["counts"].get(item["kind"], 0) + 1
    return out


#: The blocked kind of a scope whose prerequisite gds6 placed in a later
#: milestone (claunch-5lcol): the server says so (``order_broken``), and the
#: scope leaves ``ready`` until a person moves the prerequisite or the scope.
PREREQ_LATER = "prereq_later_milestone"
#: gds6's marker for a prerequisite placed in no milestone.
PREREQ_OUT = "OUT"


#: ``state(prereq=...)`` for a reader that does not decide an assignment (the
#: Fleet panel, the queue's open/done checks): the prerequisite read is one
#: GET of the whole workspace with a 30 s timeout, and those readers redraw
#: or tick on their own clock, so they leave it to the scheduler's pass.
PREREQ_NOT_READ = {"state": "unset", "error": "이 판독은 선행을 읽지 않는다(배정 판정이 아니다)"}


def _read_preds(planner: dict) -> dict:
    """gds6's ``GET /api/milestones?preds=1`` (one answer, every milestone)."""
    return planner_http.milestone_preds(planner)


def prereq_checks(board, name: str, *, read=None) -> dict:
    """Which scopes of milestone ``name`` gds6 says wait on a prerequisite
    placed in a later milestone (claunch-5lcol, gds6-0qw1.26 CONTRACT
    ``?preds=1``).

    ``{state, error, ledger_error, scopes}``. ``state`` is ``ok``, ``unknown``
    (the answer has no ``order_broken``: gds6 does not send prerequisites
    yet), ``ledger_error`` (the computed prerequisites are missing from the
    answer, so its judgement is partial and nothing is held on it), the
    read's failure (``unreachable``, ``auth``, ``refused``) or ``unset`` (no
    gds6 planner). ``scopes`` maps a frame id to the prerequisites to show,
    only for the frames whose ``order_broken`` is ``true``: the ``preds``
    entries placed in a milestone other than this one (neither ``null`` nor
    ``OUT``). Which of the two milestones is the later one is the server's
    judgement (its milestone ranking and aliases); claunch keeps no milestone
    order. ``read(planner)`` replaces :func:`_read_preds` in tests."""
    out: dict = {"state": "unset", "error": "", "ledger_error": "", "scopes": {}}
    try:
        planner = planner_of(board, find_epic(board, name)["id"])
    except MilestoneError as exc:
        out["error"] = str(exc)
        return out
    own = str(planner.get("milestone") or "")
    if str(planner.get("kind") or "") != "gds6" or not planner.get("server") or not own:
        out["error"] = "planner 가 gds6 이 아니거나 server · milestone 이 없다"
        return out
    got = (read or _read_preds)(planner)
    out["state"], out["error"] = str(got.get("state") or ""), str(got.get("error") or "")
    if out["state"] != "ok":
        return out
    body = got.get("body") or {}
    rows = [s for m in body.get("milestones") or [] if isinstance(m, dict)
            and str(m.get("milestone") or "") == own
            for s in m.get("scopes") or [] if isinstance(s, dict)]
    if not any("order_broken" in s for s in rows):
        out["state"] = "unknown"
        out["error"] = "gds6 가 선행(order_broken)을 보내지 않는다 — 계산 선행 모름"
        return out
    if body.get("ledger_error"):
        out["state"] = "ledger_error"
        out["ledger_error"] = str(body.get("ledger_error"))
        out["error"] = "gds6 원장을 읽지 못해 계산 선행이 빠진 판정이다 — 보류하지 않는다"
        return out
    for s in rows:
        frame = str(s.get("frame_id") or "")
        if not frame or s.get("order_broken") is not True:
            continue
        shown = []
        for p in s.get("preds") or []:
            if not isinstance(p, dict):
                continue
            ms = p.get("milestone")
            if ms is None or str(ms) in ("", PREREQ_OUT, own):
                continue
            shown.append({"frame": str(p.get("frame") or ""), "milestone": str(ms),
                          "kind": str(p.get("kind") or "")})
        out["scopes"][frame] = shown
    return out


def _prereq_text(prereqs: List[dict]) -> str:
    """One line naming the prerequisites a held scope waits on."""
    if not prereqs:
        return "선행이 뒤 마일스톤에 있다(gds6 order_broken)"
    return "선행이 뒤 마일스톤에 있다: " + ", ".join(
        f"{p['frame']}@{p['milestone']}" + (f" ({p['kind']})" if p.get("kind") else "")
        for p in prereqs)


#: ``blocked_kinds`` kind of a scope that waits on an open issue outside this
#: milestone's scopes (claunch-1spa0 C3).
BLOCKED_OUTSIDE = "blocked_outside_milestone"
#: The scope comment an assign refused for it writes.
BLOCKED_OUTSIDE_NOTE = "ASSIGN REFUSED"


#: The dependency kinds bd's ready reads as holding an issue back that
#: :func:`_ready_by_rows` can judge from a row: ``blocks`` (an open one holds
#: it) and ``parent-child`` (the epic is the parent; it holds nothing here).
_READY_DEP_KINDS = ("blocks", "parent-child")


def _ready_by_rows(board, scopes: List[str]) -> Dict[str, Optional[bool]]:
    """``{scope: True | False | None}``: whether each of ``scopes`` is ready
    by bd's ready rule, read from the rows (claunch-thulc) -- status
    ``open``, no assignee, type ``task``, and every ``blocks`` dependency
    closed. ``False``: an open ``blocks`` dependency holds it. ``None``
    (cannot tell): a row or a dependency that cannot be read, a status other
    than ``open``, or a dependency kind other than :data:`_READY_DEP_KINDS`
    (bd may hold an issue on it by a rule this does not repeat). Used only
    when the ready answer may be cut; the scopes passed in are the
    candidates :func:`state` would otherwise call blocked."""
    if not scopes:
        return {}
    _prefetch(board, scopes)
    rows: Dict[str, dict] = {}
    out: Dict[str, Optional[bool]] = {}
    for sid in scopes:
        try:
            rows[sid] = board.show(sid)
        except MilestoneError:
            out[sid] = None
    _prefetch(board, [b for r in rows.values() for b in _blocks_of(r)])
    for sid, r in rows.items():
        kinds = {str(d.get("dependency_type") or "blocks")
                 for d in r.get("dependencies") or [] if isinstance(d, dict)}
        if (r.get("status") != "open" or r.get("assignee")
                or r.get("issue_type", "task") != "task"
                or not kinds <= set(_READY_DEP_KINDS)):
            out[sid] = None
            continue
        verdict: Optional[bool] = True
        for b in _blocks_of(r):
            try:
                status = board.show(b).get("status")
            except MilestoneError:
                verdict = None
                continue
            if status != "closed":
                verdict = False
                break
        out[sid] = verdict
    return out


def _outside_blockers(board, scopes: List[str], kids: List[dict]) -> Dict[str, List[dict]]:
    """``{scope: [{issue, spec, frame, status}]}``: the open issues each of
    ``scopes`` waits on (blocks) that are not children of the milestone epic.
    A scope with none is absent. ``spec`` and ``frame`` come from the
    prerequisite's ``spec:<spec>:<frame>`` ref (empty when it has none)."""
    if not scopes:
        return {}
    inside = {str(r.get("id")) for r in kids}
    _prefetch(board, scopes)
    want: Dict[str, List[str]] = {}
    for sid in scopes:
        try:
            want[sid] = [b for b in _blocks_of(board.show(sid)) if b not in inside]
        except MilestoneError:
            continue
    _prefetch(board, [b for bs in want.values() for b in bs])
    out: Dict[str, List[dict]] = {}
    for sid, bs in want.items():
        rows = []
        for b in bs:
            try:
                brow = board.show(b)
            except MilestoneError:
                continue
            if brow.get("status") == "closed":
                continue
            parts = str(brow.get("external_ref") or "").split(":", 2)
            spec = parts[1] if len(parts) == 3 and parts[0] == "spec" else ""
            rows.append({"issue": b, "spec": spec, "frame": _any_frame(brow),
                         "status": str(brow.get("status") or "")})
        if rows:
            out[sid] = rows
    return out


def _outside_text(prereqs: List[dict]) -> str:
    """One line naming the outside prerequisites a blocked scope waits on."""
    return "선행이 이 마일스톤의 범위가 아니다: " + ", ".join(
        p["issue"] + (f"@{p['spec']}" if p.get("spec") else "")
        + (f" ({p['frame']})" if p.get("frame") else "") + f" [{p['status']}]"
        for p in prereqs)


#: The scope comment :func:`prereq_mismatch` writes when a design is held for
#: it (claunch-1spa0).
PREREQ_MISMATCH = "PREREQ MISMATCH"
#: The exit of ``milestone gds6 design`` held by a mismatch: no gds6 call was
#: made. Not one of gds6-worker's codes, nor 8/9/10 (spec conflict, refused
#: by permissions, decision conflict).
EXIT_PREREQ_MISMATCH = 11
#: The scope comments of ``claunch milestone dep add`` (claunch-1spa0 C2):
#: the board took the prerequisites and gds6 refused them for now (409
#: open_runs), then gds6 took them. Each carries a ``- blockers:`` line.
PREREQ_GDS6_PENDING = "PREREQ GDS6 PENDING"
PREREQ_GDS6_RECORDED = "PREREQ GDS6 RECORDED"


def pending_prereqs(texts: List[str]) -> List[str]:
    """The prerequisites of the last :data:`PREREQ_GDS6_PENDING` comment in
    ``texts`` that no later :data:`PREREQ_GDS6_RECORDED` answered: ``[]``
    when nothing waits."""
    out: List[str] = []
    for t in texts:
        if t.startswith(PREREQ_GDS6_PENDING) or t.startswith(PREREQ_GDS6_RECORDED):
            ids = _fields(t).get("blockers", "").split()
            out = ids if t.startswith(PREREQ_GDS6_PENDING) else [
                i for i in out if i not in ids]
    return out


#: gds6 prerequisite kinds a spec export writes as ``blocked_by`` (gds6
#: milestone.ts buildMilestoneSpec: manual ``after`` and the ledger's computed
#: ones). ``stands_on`` is in ``preds`` but not in the export, so a board that
#: lacks it is not a mismatch.
_EXPORTED_KINDS = ("manual", "computed")


def _blocks_of(row: dict) -> List[str]:
    """The issues ``row`` waits on with a blocks dependency, from whichever
    shape the board answered (``show``'s ``dependencies`` or a fake's
    ``blocked_by``)."""
    out = [str(x) for x in row.get("blocked_by") or []]
    for d in row.get("dependencies") or []:
        if isinstance(d, dict) and d.get("dependency_type", "blocks") == "blocks":
            out.append(str(d.get("id") or d.get("depends_on_id") or ""))
    return list(dict.fromkeys(x for x in out if x))


def _any_frame(row: dict) -> str:
    """The planner frame of an issue imported from any spec
    (``spec:<spec>:<frame>``): ``""`` for an epic, a human check or an issue
    with no such ref (a request scope, a prerequisite a worker made)."""
    if row.get("issue_type") == "epic" or is_check(row):
        return ""
    parts = str(row.get("external_ref") or "").split(":", 2)
    if len(parts) != 3 or parts[0] != "spec" or parts[2] == workspec.MILESTONE_KEY:
        return ""
    return parts[2]


def prereq_mismatch(board, name: str, frame: str, *, read=None) -> dict:
    """The scope of ``frame`` against gds6's prerequisites for it, before a
    design (claunch-1spa0).

    gds6 builds a design's ``planned_scope`` from its own prerequisites (its
    manual ``after`` and the ledger's computed ones), never from the board.
    A dependency added on the board alone (sz-m1 ww7: 6x8, 8ne, v610, z83c
    added by hand) leaves the design without them, and it gives up "no
    prerequisite" against code the milestone already has. So the design is
    held while the two disagree:

    * ``board_only``: a framed issue the scope waits on (blocks) whose frame
      is not among gds6's prerequisites of any kind;
    * ``gds6_only``: a manual or computed gds6 prerequisite whose frame is an
      open scope of this milestone that the scope does not wait on.

    ``{state, error, scope, board_only, gds6_only, notes}``; ``state`` is
    ``ok`` (agree), ``mismatch``, or a reason the comparison was not made
    and the design goes on (``unset``, ``no_scope``, ``unknown``,
    ``ledger_error``, ``unreachable``, ``auth``, ``refused``) -- a gds6 that
    does not answer must not stop the milestone. ``board_only``/``gds6_only``
    rows are ``{frame, issue}``. ``pending`` lists the prerequisites ``dep
    add`` recorded on the board while gds6 refused them for an open run
    (:data:`PREREQ_GDS6_PENDING`). ``read(planner)`` replaces
    :func:`_read_preds` in tests. Reads only."""
    out: dict = {"state": "unset", "error": "", "scope": "", "board_only": [],
                 "gds6_only": [], "notes": [], "pending": []}
    board = _snapshot(board)
    try:
        epic = find_epic(board, name)
        planner = planner_of(board, epic["id"])
    except MilestoneError as exc:
        out["error"] = str(exc)
        return out
    kids = children(board, name, epic["id"])
    by_frame = {_frame_of(r, name): r for r in kids if is_scope(r) and _frame_of(r, name)}
    row = by_frame.get(frame)
    if row is None:
        out["state"] = "no_scope"
        out["error"] = f"{frame} 는 이 마일스톤({name})의 보드 범위가 아니다 — 선행을 대조하지 않는다"
        return out
    out["scope"] = sid = str(row["id"])
    got = (read or _read_preds)(planner)
    out["state"], out["error"] = str(got.get("state") or ""), str(got.get("error") or "")
    if out["state"] != "ok":
        return out
    body = got.get("body") or {}
    srow = next((s for m in body.get("milestones") or [] if isinstance(m, dict)
                 for s in m.get("scopes") or []
                 if isinstance(s, dict) and s.get("frame_id") == frame), None)
    if srow is None or "order_broken" not in srow:
        out["state"] = "unknown"
        out["error"] = (f"gds6 가 {frame} 의 선행을 보내지 않는다" if srow is None else
                        "gds6 가 선행(order_broken)을 보내지 않는다 — 계산 선행 모름")
        return out
    if body.get("ledger_error"):
        out["state"] = "ledger_error"
        out["error"] = ("gds6 원장을 읽지 못해 계산 선행이 빠진 응답이다 — 대조하지 않는다: "
                        + str(body.get("ledger_error")))
        return out
    preds = [p for p in srow.get("preds") or [] if isinstance(p, dict) and p.get("frame")]
    gds6_all = {str(p["frame"]) for p in preds}
    gds6_exported = {str(p["frame"]) for p in preds if p.get("kind") in _EXPORTED_KINDS}
    shown = board.show(sid)
    blockers = _blocks_of(shown)
    out["pending"] = pending_prereqs([str(c.get("text") or "")
                                      for c in shown.get("comments") or []])
    _prefetch(board, [b for b in blockers if b not in {str(r["id"]) for r in kids}])
    kid_rows = {str(r["id"]): r for r in kids}
    board_frames: Dict[str, str] = {}
    for b in blockers:
        try:
            brow = kid_rows.get(b) or board.show(b)
        except MilestoneError:
            out["notes"].append(f"선행 이슈 {b} 를 보드에서 읽지 못했다 — 대조에서 뺐다")
            continue
        f = _frame_of(brow, name) or _any_frame(brow)
        if f:
            board_frames[f] = b
    out["board_only"] = [{"frame": f, "issue": i} for f, i in sorted(board_frames.items())
                         if f not in gds6_all]
    out["gds6_only"] = [{"frame": f, "issue": str(by_frame[f]["id"])}
                        for f in sorted(gds6_exported - set(board_frames))
                        if f in by_frame and by_frame[f].get("status") != "closed"]
    for p in preds:
        f = str(p["frame"])
        if f not in board_frames and p.get("kind") not in _EXPORTED_KINDS:
            out["notes"].append(f"gds6 선행 {f}({p.get('kind')})는 보드 의존이 없다 — "
                                "명세 내보내기가 싣지 않는 종류라 막지 않는다")
    out["state"] = "mismatch" if out["board_only"] or out["gds6_only"] else "ok"
    return out


def mismatch_text(name: str, got: dict) -> str:
    """The lines a held design prints and the scope's comment carries: which
    prerequisites disagree, which way, and what a person does about each."""
    sid = got.get("scope") or "?"
    lines = [f"{PREREQ_MISMATCH}: {sid} — 보드 의존과 gds6 선행이 다르다. 설계를 시작하지 "
             "않았다(gds6 는 자기 선행으로 planned_scope 를 만든다 — 이대로 설계하면 선행 "
             "범위의 코드를 모른 채 설계한다)."]
    if got.get("board_only"):
        lines.append("보드에만 있는 선행: " + ", ".join(
            f"{r['issue']}({r['frame']})" for r in got["board_only"]))
        lines.append(f"  할 일(둘 중 하나): gds6 에 선행을 기록한다 — `claunch milestone dep add "
                     f"{sid} " + " ".join(r["issue"] for r in got["board_only"])
                     + f" --spec {name} --reason ...` (gds6 가 order·unknown_prereq·cycle 로 "
                     "거절하면 사람의 결정이다). 아니면 그 의존이 틀렸으면 보드에서 뺀다: "
                     f"`claunch beads dep remove {sid} <선행 이슈>`.")
        waiting = [r["issue"] for r in got["board_only"] if r["issue"] in (got.get("pending") or [])]
        if waiting:
            lines.append(f"  gds6 기록 대기({PREREQ_GDS6_PENDING}): " + ", ".join(waiting)
                         + " — 보드에는 기록했고 gds6 는 열린 전달 실행 때문에 거절했다. 실행이 "
                         f"닫히면 `claunch milestone dep add {sid} " + " ".join(waiting)
                         + f" --spec {name} --reason ...` 를 다시 부른다(`unlock abandon` 이 "
                         "실행을 닫으면 그 자리에서 다시 시도한다).")
    if got.get("gds6_only"):
        lines.append("gds6 에만 있는 선행: " + ", ".join(
            f"{r['issue']}({r['frame']})" for r in got["gds6_only"]))
        lines.append(f"  할 일(둘 중 하나): 보드에 의존을 더한다 — `claunch beads dep add {sid} "
                     "<선행 이슈> -t blocks`. 아니면 gds6 의 그 선행이 틀렸으면 gds6 에서 뺀다 "
                     f"(`claunch milestone gds6 pred-override` remove, 수동 선행은 gds6 화면).")
    lines.append("고친 뒤 같은 design 명령을 다시 부른다.")
    return "\n".join(lines)


def _frame_of(row: dict, name: str) -> str:
    """The planner frame a scope was imported from (``spec:<name>:<frame>``);
    ``""`` for a scope made from a request with no frame."""
    ref = str(row.get("external_ref") or "")
    prefix = f"spec:{name}:"
    return ref[len(prefix):] if ref.startswith(prefix) else ""


def state(board, name: str, *, concurrency: int = DEFAULT_CONCURRENCY,
          clerk: Optional[dict] = None, prereq: Optional[dict] = None) -> dict:
    """Where the milestone stands and what the scheduler does next.

    ``next`` is ``assign`` (a ready scope and room under ``concurrency``),
    ``wait`` (scopes remain open: active, deferred, decision-wait, blocked,
    clerk-wait or ready without room), ``confirm`` (every scope closed, the
    human check open) or ``done``. Decision-wait and deferred scopes take no
    room: the other scopes proceed past them. A held scope (``held``) is never
    ready and never ``active`` or ``reconcile``, so it takes no room either:
    an unassigned one waits in ``blocked`` until the hold is released, an
    assigned one stays in ``assignments`` under its worker.
    ``direct`` lists the scopes made from a request with no planner frame
    (:data:`LABEL_DIRECT`), whatever their state, so a person can tell them
    from the imported ones. ``moved`` lists the children closed because gds6
    moved their frame to another milestone (:data:`LABEL_MOVED`,
    claunch-zgrbz); they are in no other group and not in ``scopes``, so they
    neither take room nor make ``confirm`` think every scope is done.

    ``clerk_wait`` holds the ready scopes whose clerk record is not a pass at
    the plan revision and design there now (:func:`clerk_checks`); they leave
    ``ready`` so the gate is this one place. ``clerk`` carries the read's
    state, the clerk session (generation, held/stopped/absent) and one line
    per waiting scope. When the records cannot be read (GDS6 UNREACHABLE) the
    gate opens: nothing moves to ``clerk_wait`` and :func:`assign` records
    the assignment as unchecked. ``clerk`` may be passed in (one read per
    pass; :func:`clerk_checks` answers).

    A scope gds6 says waits on a prerequisite placed in a later milestone
    (:func:`prereq_checks`, claunch-5lcol) leaves ``ready`` for ``blocked``,
    and ``blocked_kinds`` names why: ``{scope: {kind: PREREQ_LATER,
    prereqs: [{frame, milestone, kind}], text}}``. ``prereq`` carries the
    read's ``state`` and ``error``; when it is not ``ok`` (no prerequisites
    from gds6 yet, a ledger error, an outage) nothing moves and the reason
    stays there. ``prereq`` may be passed in, as ``clerk`` is.

    The board is read through one :class:`_Snapshot`, so the questions this
    answer needs are asked once each however many helpers ask them."""
    board = _snapshot(board)
    epic = find_epic(board, name)
    kids = children(board, name, epic["id"])
    scopes = [r for r in kids if is_scope(r)]
    checks = [r for r in kids if is_check(r)]
    # The query's rows are the ready set. Their order is ranked here, not
    # taken from the query: priority first (lower number first), then creation
    # order (``created_at``), then the id -- one order for one board. Ranking
    # it here keeps the assignment order fixed should the binary behind
    # ``ready`` change its own sort (claunch-workspec-ready-dispatcher-uegb4
    # scope 3). A priority that is not an int sorts last, after every real
    # one, as in :func:`scope_rows`; a row with no ``created_at`` sorts after
    # the timed ones. Neither falls back to the query's order.
    ready_rows = list(board.ready(epic["id"]))
    order = [r.get("id") for r in ready_rows]
    cut_fn = getattr(board, "ready_cut", None)
    cut = str(cut_fn(epic["id"]) or "") if callable(cut_fn) else ""
    out: Dict[str, List[str]] = {k: [] for k in (
        "closed", "deferred", "decision", "reconcile", "held", "active", "ready",
        "blocked", "direct", "clerk_wait", "moved", "unknown")}
    #: Candidates the ready answer left out while it may be cut: judged from
    #: their own rows below rather than read as blocked.
    unsure: List[str] = []
    # Moved away (claunch-zgrbz): listed apart, never closed, active or ready.
    out["moved"] = [r["id"] for r in kids if is_moved(r)]
    for r in scopes:
        sid, status = r["id"], r.get("status")
        if is_direct(r):
            out["direct"].append(sid)
        if status != "closed" and LABEL_HOLD in _labels(r):
            out["held"].append(sid)
        if status == "closed":
            out["closed"].append(sid)
        elif status == "deferred":
            out["deferred"].append(sid)
        elif LABEL_DECISION in _labels(r):
            out["decision"].append(sid)
        elif LABEL_HOLD in _labels(r):
            # Held, assigned or not (claunch-uaham): it takes no room under
            # ``concurrency`` and is not reconciling -- a person releases it
            # first. An unassigned one also waits in ``blocked``; an assigned
            # one stays in ``assignments`` under its worker.
            if not r.get("assignee"):
                out["blocked"].append(sid)
        elif r.get("assignee"):
            out["active"].append(sid)
            if LABEL_RECONCILE in _labels(r):
                out["reconcile"].append(sid)
        elif sid in order:
            out["ready"].append(sid)
        elif cut:
            unsure.append(sid)
        else:
            out["blocked"].append(sid)
    # A ready answer that may be cut (claunch-thulc: a board host on older
    # code answers at most 100 rows) does not make the scopes it left out
    # blocked: each is judged from its own row by bd's ready rule, and one
    # that cannot be judged is ``unknown`` -- assign does not refuse it.
    for sid, verdict in _ready_by_rows(board, unsure).items():
        if verdict is True:
            out["ready"].append(sid)
            ready_rows.append(board.show(sid))
        elif verdict is False:
            out["blocked"].append(sid)
        else:
            out["unknown"].append(sid)
    warnings = [cut] if cut else []

    def _rank(sid: str) -> tuple:
        # The lookup is a scan per scope, so the sort is O(n^2) in the ready
        # set. A milestone has a handful of ready scopes; should that grow to
        # the hundreds, index ``ready_rows`` by id first.
        row = next(r for r in ready_rows if r.get("id") == sid)
        prio = row.get("priority")
        # ``"~"`` sorts after every ISO stamp and every digit, so an untimed
        # row follows the timed ones; ``bool`` is an int subclass, so it is
        # read as its number.
        return (prio if isinstance(prio, int) else 99,
                str(row.get("created_at") or "~"), str(sid))

    out["ready"].sort(key=_rank)
    # A prerequisite gds6 placed in a later milestone (claunch-5lcol): the
    # scope cannot start until a person moves one of them, so it is not
    # ready. The server judges the order; this reads its verdict.
    pq = prereq if prereq is not None else prereq_checks(board, name)
    blocked_kinds: Dict[str, dict] = {}
    if str(pq.get("state") or "") == "ok" and pq.get("scopes"):
        frames = {_frame_of(r, name): r["id"] for r in scopes if _frame_of(r, name)}
        for frame, prereqs in (pq.get("scopes") or {}).items():
            sid = frames.get(frame)
            if sid is None or sid not in out["ready"]:
                continue
            blocked_kinds[sid] = {"kind": PREREQ_LATER, "prereqs": list(prereqs),
                                  "text": _prereq_text(list(prereqs))}
        out["ready"] = [i for i in out["ready"] if i not in blocked_kinds]
        out["blocked"] += [i for i in blocked_kinds if i not in out["blocked"]]
    # Why a blocked scope waits when its open prerequisite is not one of this
    # milestone's scopes (claunch-1spa0 C3). The board's ready query already
    # leaves it out; this only names the reason, so the scheduler and the
    # assign refusal say what a person does instead of "not ready". Which
    # milestone a prerequisite may sit in is gds6's judgement (order_broken
    # above, move-after's 400 order); none is made here. Readers that decide
    # no assignment (PREREQ_NOT_READ) skip the extra reads.
    if prereq is not PREREQ_NOT_READ:
        waiting = [i for i in out["blocked"] if i not in blocked_kinds
                   and i not in out["held"]]
        for sid, prereqs in _outside_blockers(board, waiting, kids).items():
            blocked_kinds[sid] = {"kind": BLOCKED_OUTSIDE, "prereqs": prereqs,
                                  "text": _outside_text(prereqs)}
    # The clerk's records gate assignment (claunch-bf53p): a ready scope whose
    # record is not a pass at the plan revision and design there now leaves
    # ``ready`` for ``clerk_wait``. A read that failed holds nothing.
    ck = clerk if clerk is not None else clerk_checks(board, name)
    items: Dict[str, dict] = {}
    if str(ck.get("state") or "") == "ok":
        known = ck.get("scopes") or {}
        by_frame = {_frame_of(r, name): r["id"] for r in scopes if _frame_of(r, name)}
        for sid in list(out["ready"]):
            frame = next((f for f, i in by_frame.items() if i == sid), "")
            if not frame:
                continue  # a scope made from a request, not from a frame
            item = known.get(frame)
            if not isinstance(item, dict):
                # The answer is readable and carries no row for this framed
                # scope: a record that is not there is not a pass either.
                item = _clerk_item(CLERK_NO_RECORD, {}, ck.get("plan_revision") or 0,
                                   ck.get("clerk") or {}, now=time.time())
            if item.get("wait"):
                reason, err = clerk_reason(frame, ck.get("queue"))
                items[sid] = {**item, "reason": reason, "server_error": err}
        if items:
            out["clerk_wait"] = [sid for sid in out["ready"] if sid in items]
            out["ready"] = [sid for sid in out["ready"] if sid not in items]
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
    # Who holds what (claunch-n5fvj): every open scope with an assignee,
    # under that worker, in the scopes' board order. Decision-wait and held
    # scopes stay under their worker -- they take no room, but the worker is
    # still the one waiting on them.
    assignments: Dict[str, List[str]] = {}
    for r in scopes:
        if r.get("status") not in ("closed", "deferred") and r.get("assignee"):
            assignments.setdefault(str(r["assignee"]), []).append(r["id"])
    # Parked (claunch-2ybw3.3): nothing moves without a person. Every open
    # scope waits on a decision or a hold, no worker holds one and none is
    # ready or reconciling. A deferred or blocked scope can come free without
    # a person (an outside issue closes), so it keeps the scheduler's timer.
    # A clerk wait keeps the timer too: the clerk records again on its own
    # (the card names the person's move when it cannot).
    waiting_on_person = set(out["decision"]) | set(out["held"])
    open_ids = [r["id"] for r in scopes if r.get("status") != "closed"]
    parked = (nxt == "wait" and bool(open_ids) and not out["active"]
              and not out["ready"] and not out["reconcile"]
              and all(i in waiting_on_person for i in open_ids))
    clerk_out = {"state": str(ck.get("state") or ""), "error": str(ck.get("error") or ""),
                 "plan_revision": int(ck.get("plan_revision") or 0),
                 "session": ck.get("clerk") or {},
                 "unread": str(ck.get("state") or "") in ("unreachable", "auth", "refused"),
                 "kinds": {sid: it["kind"] for sid, it in items.items()},
                 "text": {sid: it["text"] for sid, it in items.items()},
                 "counts": ck.get("counts") or {},
                 "reasons": {sid: it["reason"] for sid, it in items.items()},
                 "errors": {sid: it["server_error"] for sid, it in items.items()
                            if it["server_error"]},
                 "reason_counts": {r: n for r in CLERK_REASONS
                                   if (n := sum(1 for it in items.values()
                                                if it["reason"] == r))},
                 "queue_state": str((ck.get("queue") or {}).get("state") or "unset")}
    return {"spec": name, "epic": epic["id"], "next": nxt,
            "check": check["id"] if check else None,
            "check_status": check.get("status") if check else None,
            "scopes": len(scopes), "concurrency": max(1, concurrency),
            "assignments": assignments, "parked": parked, "clerk": clerk_out,
            "warnings": warnings,
            "blocked_kinds": blocked_kinds,
            "prereq": {"state": str(pq.get("state") or ""), "error": str(pq.get("error") or ""),
                       "ledger_error": str(pq.get("ledger_error") or "")},
            # An empty ``unknown`` (claunch-thulc) is left out, so a whole
            # ready answer keeps the digest it had before the group existed.
            "digest": state_digest(nxt, {k: v for k, v in out.items()
                                         if k != "unknown" or v}, assignments,
                                   extra={"clerk": {s: i["kind"] for s, i in items.items()},
                                          **({"prereq": {s: [p["frame"] for p in b["prereqs"]]
                                                         for s, b in blocked_kinds.items()}}
                                             if blocked_kinds else {})}),
            **out}


#: A worker's place in the scheduler's dispatch (claunch-rlta1). ``idle``:
#: assignee of no open scope -- the one kind a scope may be assigned to.
#: ``active``: holds a scope that is running. ``parked``: every scope it holds
#: waits on a decision or a hold. Those take no room under ``concurrency``,
#: but a worker runs one scope at a time, so a parked worker cannot take
#: another (sz-m1: two decision-wait workers, ready scopes, no assignment --
#: s1433 m-924e8ad0).
WORKER_IDLE, WORKER_ACTIVE, WORKER_PARKED = "idle", "active", "parked"

#: The workflow of a scope worker (claunch-zcimd). The scheduler has other
#: children -- the verifier (milestone-verify-v2) and one-off investigation
#: children (improv-worker-v2) -- that hold no scope and must not be classed
#: idle: an idle worker is the one a scope is assigned to and the one the
#: dispatch's cleanup kills.
SCOPE_WORKER_WORKFLOW = "milestone-worker-v2"


def workers(st: dict, sessions: List[dict], delegations: Optional[List[dict]] = None) -> dict:
    """Each live scope worker among the scheduler's children, classed for
    dispatch.

    ``st`` is :func:`state`'s answer; ``sessions`` the children
    (``{name, status, workflow?}``, as ``GET /api/sessions/<s>/children``
    lists them); ``delegations`` the spawn delegations the scheduler holds
    there. ``{workers, idle, active, parked, room}``: ``room`` is how many
    more members the delegations allow with no card (``None``: no
    delegation -- a spawn goes to the card).

    A child whose ``workflow`` is known and is not
    :data:`SCOPE_WORKER_WORKFLOW` is no worker and gets no row, unless it
    holds a scope (the assignment is the record that it works on one). A child whose
    workflow is unknown (empty) is classed as before."""
    waiting = set(st.get("decision") or []) | set(st.get("held") or [])
    holding = st.get("assignments") or {}
    rows: List[dict] = []
    for s in sessions:
        name = str(s.get("name") or "")
        if not name or str(s.get("status") or "") in ("exited", "unknown", ""):
            continue
        flow = str(s.get("workflow") or "")
        if flow and flow != SCOPE_WORKER_WORKFLOW and not holding.get(name):
            continue
        scopes = list(holding.get(name) or [])
        if not scopes:
            kind = WORKER_IDLE
        elif all(x in waiting for x in scopes):
            kind = WORKER_PARKED
        else:
            kind = WORKER_ACTIVE
        rows.append({"session": name, "class": kind, "scopes": scopes,
                     "workflow": str(s.get("workflow") or "")})
    room = None
    if delegations:
        room = sum(max(0, int(d.get("max") or 0) - int(d.get("live") or 0))
                   for d in delegations)
    return {"workers": rows,
            "idle": [r["session"] for r in rows if r["class"] == WORKER_IDLE],
            "active": [r["session"] for r in rows if r["class"] == WORKER_ACTIVE],
            "parked": [r["session"] for r in rows if r["class"] == WORKER_PARKED],
            "room": room}


def state_digest(nxt: str, groups: Dict[str, List[str]],
                 assignments: Dict[str, List[str]],
                 extra: Optional[dict] = None) -> str:
    """A short hash of where the milestone stands: ``next``, every scope's
    group and who holds what. Equal digests mean a scheduler pass changed
    nothing it can see, and its wait may grow (wait.backoff, claunch-2ybw3.3)."""
    body = json.dumps({"next": nxt, "groups": {k: sorted(v) for k, v in groups.items()},
                       "assignments": {k: sorted(v) for k, v in assignments.items()},
                       "extra": extra or {}},
                      sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


#: A scope's state as the Fleet status panel names it (claunch-n5fvj).
SCOPE_STATES = ("waiting", "active", "decision", "candidate", "merged", "failed")
DESIGN = "DESIGN"
SCOPE_REPORT = "SCOPE REPORT"
_HOLD_LINE = re.compile(r"^HOLD:\s*(.*?)(?:\s+\(by ([^()]+)\))?\s*$", re.S)
_DESIGN_LINE = re.compile(r"^DESIGN\s+(\S+)\s+@\s+(\S+)")
_BASE_BRANCH = re.compile(r"브랜치\s+(\S+)")
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


def scope_rows(board, name: str, clerk: Optional[dict] = None) -> List[dict]:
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
    (what the scheduler asked the user); ``host`` from the newest assignment's
    ``@ <host>`` (empty: the scheduler's machine). ``clerk`` is the clerk's
    record line of the scope (:func:`clerk_checks`): ``{kind, text, wait,
    stale_wait, unchecked}`` -- why it waits, what clears it and who that is;
    a scope assigned while the records could not be read says so from its
    ``CLERK UNCHECKED`` comment. Reads only (the clerk read is one cached GET
    pair unless ``clerk`` is passed in); the board is read through one
    :class:`_Snapshot`, so a scope's comments are asked for once."""
    board = _snapshot(board)
    ck = clerk if clerk is not None else clerk_checks(board, name)
    epic = find_epic(board, name)
    scopes = sorted((r for r in children(board, name, epic["id"]) if is_scope(r)),
                    key=lambda r: (r.get("priority") if isinstance(r.get("priority"), int)
                                   else 99, str(r.get("id"))))
    _prefetch(board, [r["id"] for r in scopes])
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
               "assigned_at": "", "host": "", "failures": {
                   k: v for k, v in count_failures(texts).items()
                   if k in ("counted", "unreachable")}}
        ref = str(r.get("external_ref") or "")
        if ref.startswith(prefix):
            row["frame"] = ref[len(prefix):]
        last = {"assigned": -1, "report": -1, "failed": -1}
        for i, (c, t) in enumerate(zip(comments, texts)):
            if t.startswith(ASSIGNED):
                last["assigned"] = i
                row["assigned_at"] = str(c.get("created_at") or "")
                h = _ASSIGNED_HOST.match(t)
                row["host"] = h.group(1) if h else ""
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
        row["clerk"] = _clerk_row(row, ck, texts)
        rows.append(row)
    return rows


def _clerk_row(row: dict, ck: dict, texts: List[str]) -> dict:
    """The clerk line of one scope row: its wait (or pass) record, and
    whether it was assigned while the records could not be read."""
    unchecked = any(t.startswith(CLERK_UNCHECKED) for t in texts)
    item = (ck.get("scopes") or {}).get(row.get("frame") or "") if row.get("frame") else None
    if not isinstance(item, dict) and row.get("frame") and str(ck.get("state") or "") == "ok":
        # Readable answer, no row for this frame: the gate holds it as
        # ``no_record``, and the card says the same thing (claunch-bf53p).
        item = _clerk_item(CLERK_NO_RECORD, {}, ck.get("plan_revision") or 0,
                           ck.get("clerk") or {}, now=time.time())
    if not isinstance(item, dict):
        item = {}
    text = str(item.get("text") or "")
    if not text:
        if str(ck.get("state") or "") == "unreachable":
            text = "GDS6 UNREACHABLE — 확인 기록을 읽지 못했다(범위 실패 아님)"
        elif unchecked:
            text = "확인 기록 없음"
        else:
            return {}
    if unchecked and not text.startswith("확인 못 한 채 배정됨"):
        text = "확인 못 한 채 배정됨 — " + text
    reason, err = (clerk_reason(str(row.get("frame") or ""), ck.get("queue"))
                   if item.get("wait") else ("", ""))
    return {"kind": str(item.get("kind") or ("unchecked" if unchecked else "")),
            "text": text, "wait": bool(item.get("wait")), "unchecked": unchecked,
            "stale_wait": bool(item.get("stale_wait")),
            "clerk_state": str(item.get("clerk_state") or ""),
            "unlock": str(item.get("unlock") or ""),
            "reason": reason, "server_error": err,
            "pass_markers": list(item.get("pass_markers") or [])}


def ready(board, name: str) -> List[dict]:
    """The fixed query's rows: the epic's direct, unassigned task children.

    br's ``ready --parent`` answers direct children; bd 1.3.4's answers every
    descendant ("Filter to descendants", no direct-only flag), so the rows are
    kept to the epic's parent-child dependents (:func:`children`) -- a
    worker's sub-issue under a scope is not handed out on either binary.

    One :class:`_Snapshot` answers its three questions once each."""
    board = _snapshot(board)
    epic = find_epic(board, name)
    direct = {r.get("id") for r in children(board, name, epic["id"])}
    return [r for r in board.ready(epic["id"]) if is_scope(r) and r.get("id") in direct]


def _scope(board, name: str, scope: str, *, moved: bool = False,
           epic_shown: Optional[dict] = None) -> dict:
    """The scope ``scope`` of milestone ``name``. ``moved`` also answers a
    scope that moved away (:func:`is_moved`) -- ``unlock revert`` and
    ``reconcile`` bring those back. ``epic_shown`` receives the epic's
    ``show`` (with its ``id``)."""
    epic = find_epic(board, name)
    if epic_shown is not None:
        epic_shown["id"] = epic["id"]
    for r in children(board, name, epic["id"], shown=epic_shown):
        if r.get("id") == scope:
            if not (is_scope(r) or (moved and is_moved(r))):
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
           concurrency: int = DEFAULT_CONCURRENCY, by: str = "", host: str = "") -> dict:
    """Give ready ``scope`` to ``worker``: assignee + one comment.

    ``host`` names the machine the scope runs on when it is not the
    scheduler's (claunch-u5ql1): ``worker`` is then that host's sub-lead
    (``milestone-host-v2``), which runs the scope on a worker of its own
    daemon. The comment reads ``MILESTONE ASSIGNED: <worker> @ <host>``; the
    overlap checks (:func:`outside`) read the same board whatever the host."""
    host = str(host or "").strip()
    if host and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", host):
        raise MilestoneError(f"--host {host!r}: a host name (letters, digits, . _ -)")
    # The checks below read the epic, its children and the ready query four
    # times over; one snapshot answers each once (claunch-cc1j6). Its life
    # ends at the first write, which goes to the board itself.
    snap = _snapshot(board)
    row = _scope(snap, name, scope)
    st = state(snap, name, concurrency=concurrency)
    clerk = st.get("clerk") or {}
    if scope in st.get("clerk_wait", []):
        why = str((clerk.get("text") or {}).get(scope) or (clerk.get("kinds") or {}).get(scope) or "")
        raise MilestoneError(
            f"{scope}: 서기 확인이 통과가 아니다 — {why}. 배정하지 않는다"
            "(서기가 현재 판·설계로 다시 기록해야 풀린다)")
    why = (st.get("blocked_kinds") or {}).get(scope)
    if why and why.get("kind") == PREREQ_LATER:
        raise MilestoneError(
            f"{scope}: {why['text']}. 배정하지 않는다(선행이나 이 범위를 옮기는 것은 "
            "사람의 결정이다 — gds6 배치를 고치거나 unlock 으로 옮긴다)")
    if why and why.get("kind") == BLOCKED_OUTSIDE:
        text = (f"{BLOCKED_OUTSIDE_NOTE}: {scope} — {why['text']}. 배정하지 않는다. 할 일(사람의 "
                "결정): 선행 범위를 이 마일스톤으로 가져오거나(gds6 배치·`claunch milestone "
                "unlock move-after <선행 범위> --milestone <이 마일스톤>`) 이 범위를 선행의 "
                "마일스톤으로 옮긴다(`unlock move-after "
                f"{scope} --milestone <선행의 마일스톤>`). 의존이 틀렸으면 보드에서 뺀다: "
                f"`claunch beads dep remove {scope} <선행 이슈>`.")
        try:
            last = [c for c in _comments(board, scope) if c.startswith(BLOCKED_OUTSIDE_NOTE)]
            if not last or last[-1] != text:
                board.comment(scope, text)
        except MilestoneError:
            pass  # the refusal below still says it
        raise MilestoneError(text)
    # A scope the cut ready answer could not settle (claunch-thulc) is not
    # refused as "not ready": the board host's old limit is not the scope's.
    unknown = scope in (st.get("unknown") or [])
    if scope not in st["ready"] and not unknown:
        raise MilestoneError(f"{scope}: not ready (status {row.get('status')}, "
                             f"assignee {row.get('assignee') or '-'})")
    if (st["next"] != "assign" if not unknown
            else len(st["active"]) >= st["concurrency"]):
        raise MilestoneError(f"{scope}: {len(st['active'])} scope(s) in progress "
                             f"already, concurrency {st['concurrency']}")
    warned = " — ".join(st.get("warnings") or []) if unknown else ""
    board.update(scope, "--assignee", worker)
    board.comment(scope, f"{ASSIGNED}: {worker}" + (f" @ {host}" if host else "")
                  + (f" (by {by})" if by else "")
                  + (f"\nready 여부 미확인으로 배정: {warned}" if warned else ""))
    # The records could not be read, so this assignment went out unchecked
    # (decision d1: one outage does not stop every milestone). The comment is
    # the trace the Fleet card reads back. ``unset`` -- no planner block, no
    # server -- is not an outage: there is nothing that should have answered.
    unchecked = str(clerk.get("state") or "") in ("unreachable", "auth", "refused")
    if unchecked:
        board.comment(scope, f"{CLERK_UNCHECKED}: 서기 확인 기록을 읽지 못한 채 배정됐다 "
                              f"({clerk.get('state') or 'unknown'}"
                              + (f": {clerk['error']}" if clerk.get("error") else "") + ")")
    return {"scope": scope, "worker": worker, **({"host": host} if host else {}),
            **({"clerk_unchecked": True} if unchecked else {}),
            **({"ready_unknown": True, "warnings": list(st.get("warnings") or [])}
               if unknown else {})}


def failures(board, scope: str) -> Dict[str, int]:
    return count_failures(_comments(board, scope))


def retract_failure(board, name: str, scope: str, *, why: str, by: str,
                    limit: int = DEFAULT_FAIL_LIMIT) -> dict:
    """Take one counted failure of ``scope`` back (claunch-7rmck): a failure
    whose cause was not the scope -- the repository's environment, shown by
    the same test failing on the integration branch's HEAD. Writes ``FAILURE
    RETRACTED by <by>: <why>``. A deferred scope stays deferred: a person
    (or the scheduler, per milestone-scheduler-v2) picks it up again."""
    if not str(why or "").strip():
        raise MilestoneError("fail --retract: --why names the grounds (it goes on the board)")
    if not str(by or "").strip():
        raise MilestoneError("fail --retract: --by names who retracts it")
    row = _scope(board, name, scope)
    if failures(board, scope)["counted"] < 1:
        raise MilestoneError(f"{scope}: no counted failure to retract")
    board.comment(scope, f"{FAILURE_RETRACTED} by {by.strip()}: {why.strip()}")
    counts = failures(board, scope)
    deferred = row.get("status") == "deferred"
    return {"scope": scope, "retracted": True, **counts, "limit": limit,
            "deferred": deferred,
            **({"note": "the scope stays deferred: br undefer to pick it up again"}
               if deferred else {})}


def record_failure(board, name: str, scope: str, kind: str, detail: str, *,
                   limit: int = DEFAULT_FAIL_LIMIT) -> dict:
    """One failure on ``scope``. ``candidate``/``worker`` count toward
    ``limit`` and defer the scope when it is reached; ``unreachable`` (the
    planner could not be reached) and ``play`` (a verify item that failed its
    play check, claunch-hj97k.1) are counted apart and never defer."""
    if kind not in FAILURE_KINDS:
        raise MilestoneError(f"kind: one of {', '.join(FAILURE_KINDS)}")
    _scope(board, name, scope)
    before = failures(board, scope)
    board.comment(scope, f"{FAILURE_KINDS[kind]}: {detail}".strip())
    counts = failures(board, scope)
    # A repeat of a candidate already counted adds nothing, so it does not
    # defer either (claunch-7rmck: the same candidate called again with --json).
    deferred = (kind in COUNTED_KINDS and counts["counted"] >= limit
                and counts["counted"] > before["counted"])
    if deferred:
        board.defer(scope)
        board.comment(scope, f"{DEFERRED}: {counts['counted']} failure(s), "
                             f"limit {limit} — a person picks it up again "
                             "(br undefer)")
    return {"scope": scope, "kind": kind, **counts, "limit": limit,
            "deferred": deferred,
            "repeat": counts["repeated"] > before["repeated"]}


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
    return {"scope": scope, "decision": not clear, "changed": has == clear}


def decision_clear_command(name: str, scope: str) -> str:
    """The command that takes ``scope`` out of decision wait
    (:data:`LABEL_DECISION`): only :func:`mark_decision` with ``clear``
    removes that label -- ``hold --release`` removes :data:`LABEL_HOLD`
    alone (claunch-blpc2)."""
    import shlex
    return f"claunch milestone decision {shlex.quote(scope)} --spec {shlex.quote(name)} --clear"


def hold(board, name: str, scope: str, reason: str = "", *,
         release: bool = False, by: str = "") -> dict:
    """Hold ``scope`` while a question to the user about it is open, or
    release it. A held scope is not merged or closed (:func:`integrate`
    answers ``held``) and not assigned (:func:`state` keeps it out of
    ``ready``). The scheduler holds before it asks and releases when the
    answer has come (claunch-60fzx: a scope merged at 23:28 while the user's
    answer to the question about it came at 23:31).

    A release leaves :data:`LABEL_DECISION` alone -- the two labels mean
    different things -- but says when it is still on the scope
    (``decision_wait`` and the ``clear`` command): a scope released here
    still does not integrate while it waits on a decision (claunch-blpc2)."""
    row = _scope(board, name, scope)
    labels = _labels(row)
    has = LABEL_HOLD in labels
    who = f" (by {by})" if by else ""
    if release:
        if has:
            board.update(scope, "--remove-label", LABEL_HOLD)
            board.comment(scope, f"{HOLD_RELEASED}: {reason}".rstrip(": ") + who)
        out = {"scope": scope, "held": False, "changed": has,
               "decision_wait": LABEL_DECISION in labels}
        if out["decision_wait"]:
            out["clear"] = decision_clear_command(name, scope)
        return out
    if not reason.strip():
        raise MilestoneError("hold: --reason is required (what the user is asked)")
    if not has:
        board.update(scope, "--add-label", LABEL_HOLD)
    board.comment(scope, f"{HOLD}: {reason}{who}")
    return {"scope": scope, "held": True, "changed": not has}


def mark_awaiting_integrate(board, issue: str) -> dict:
    """Put :data:`LABEL_AWAITING_INTEGRATE` on scope ``issue`` (the worker
    published its result; it now waits for ``integrate``). Idempotent;
    returns ``{"scope", "labeled", "changed"}``. Raises when the board
    refuses the write (the publish caller reports it as a warning)."""
    if not issue:
        return {"scope": issue, "labeled": False, "changed": False}
    try:
        present = LABEL_AWAITING_INTEGRATE in _labels(board.show(issue))
    except Exception:  # noqa: BLE001 - unknown: try to add it anyway
        present = False
    if present:
        return {"scope": issue, "labeled": True, "changed": False}
    board.update(issue, "--add-label", LABEL_AWAITING_INTEGRATE)
    return {"scope": issue, "labeled": True, "changed": True}


def clear_awaiting_integrate(board, issue: str, *, known: Optional[bool] = None) -> bool:
    """Take :data:`LABEL_AWAITING_INTEGRATE` off ``issue`` when it is there;
    whether it was removed. Never raises: the caller (``integrate``) must not
    fail a merge or a refusal because the label could not be read or removed.
    ``known`` is the answer from a row the caller already read (True: the
    label is there, False: it is not); None reads the row here."""
    if not issue:
        return False
    try:
        if known is None:
            known = LABEL_AWAITING_INTEGRATE in _labels(board.show(issue))
        if not known:
            return False
        board.update(issue, "--remove-label", LABEL_AWAITING_INTEGRATE)
        return True
    except Exception:  # noqa: BLE001
        return False


def mark_candidates_awaiting(board, name: str, *, on_result=None) -> dict:
    """One-off catch-up for runs already in flight (sched th-e8db67
    m-42746270): scopes whose state is ``candidate`` (open, the worker's
    ``SCOPE REPORT`` newer than the last assignment and candidate failure)
    get :data:`LABEL_AWAITING_INTEGRATE`. Other scopes are left alone.

    Returns ``{"labeled", "already", "failed"}`` lists of scope ids
    (``failed`` holds ``{"scope", "why"}``). A failure does not stop the
    remaining scopes: ``on_result(scope, status, why)`` is called as each
    scope is handled (status ``labeled``/``already``/``failed``) so a caller
    can report progress before the run ends. Safe to run again: a scope that
    already has the label is a no-op (``already``)."""
    labeled: List[str] = []
    already: List[str] = []
    failed: List[dict] = []

    def say(iid: str, status: str, why: str = "") -> None:
        if on_result is not None:
            on_result(iid, status, why)

    for row in scope_rows(board, name):
        if row.get("state") != "candidate":
            continue
        iid = str(row.get("id") or "")
        try:
            out = mark_awaiting_integrate(board, iid)
        except Exception as exc:  # noqa: BLE001 - report, keep going
            why = f"could not add {LABEL_AWAITING_INTEGRATE}: {exc}"
            failed.append({"scope": iid, "why": why})
            say(iid, "failed", why)
            continue
        if out["changed"]:
            labeled.append(iid)
            say(iid, "labeled")
        else:
            already.append(iid)
            say(iid, "already")
    return {"labeled": labeled, "already": already, "failed": failed}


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


def _path(p: str) -> str:
    p = str(p or "").strip().replace("\\", "/")
    return p[2:] if p.startswith("./") else p


def _split(text: str) -> List[str]:
    return [_path(x) for x in re.split(r"[,\s]+", str(text or "")) if _path(x)]


def allowlist_of(board, scope: str) -> List[str]:
    """The files ``scope`` may touch, as its comments record them: every
    ``허용 파일:`` line of its ``DESIGN`` comments (the packet's own lines,
    ``미지정`` skipped) and every path of its ``OUTSIDE ALLOWLIST`` comments."""
    return list(dict.fromkeys(_design_allowlist(board, scope) + _outside_paths(board, scope)))


def _design_allowlist(board, scope: str) -> List[str]:
    return [p for t in _comments(board, scope) if t.startswith(DESIGN)
            for m in _ALLOW_LINE.finditer(t) for p in _split(m.group(1)) if p != "미지정"]


def _allow_warnings(board, scope: str) -> List[str]:
    """One warning when ``scope`` has ``DESIGN`` comments, its allowlist reads
    empty, and no ``DESIGN`` comment carries a ``허용 파일:`` line at all: the
    line was not read (claunch-qx50h). A line that says ``미지정`` is an answer
    and is not warned about."""
    designs = [t for t in _comments(board, scope) if t.startswith(DESIGN)]
    if not designs or _design_allowlist(board, scope):
        return []
    if any(_ALLOW_LINE.search(t) for t in designs):
        return []
    heads = "; ".join(t.splitlines()[0] for t in designs)
    return [f"{scope}: 허용 파일 줄을 DESIGN 코멘트에서 읽지 못해 allowlist가 비었다 — {heads}"]


def glob_re(glob: str) -> "re.Pattern[str]":
    """gds6's ``globToRe`` (issue-gen ``src/scan.ts``), the owner of
    ``excluded_globs``: ``**/`` is zero or more directories (the root
    included), ``**`` anything, ``*`` anything but ``/``; the rest is literal.
    ``fnmatch`` differs on both counts (its ``*`` crosses ``/`` and
    ``**/X/**`` misses a root-level ``X/a``), so it is not used here."""
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(f"^{out}$")


def _matches(path: str, glob: str) -> bool:
    """``glob`` holds ``path`` once its ``..`` are folded (:func:`_normal`):
    ``src/../Content/x`` is ``Content/x`` and so meets ``Content/**``."""
    return bool(glob_re(_path(glob)).match(_normal(path)))


def _escapes(path: str) -> bool:
    """``path`` names a place outside the repository root: it still climbs
    above it after its ``..`` are folded (``../x``, ``a/../../x``), or it is
    absolute -- rooted (``/etc/passwd``, UNC ``//server/x``) or carrying a
    drive letter (``C:/x``, ``c:/x``, drive-relative ``C:x``). A backslash
    spelling (``C:\\x``, ``\\\\server\\x``) reaches here already turned into
    ``/`` by :func:`_path`. No allowlist entry holds such a path and no
    worker edits it (claunch-pirmt.1, claunch-pirmt.2)."""
    n = _normal(path)
    return (n == ".." or n.startswith("../") or n.startswith("/")
            or bool(re.match(r"[A-Za-z]:", n)))


def _under(path: str, entry: str) -> bool:
    """``path`` lies beneath ``entry`` read as a directory (``src/foo`` and
    ``src/foo/`` both hold ``src/foo/x.py``). A glob entry is left to
    :func:`_matches`; a file entry holds nothing beneath it, so the prefix
    never fires for it."""
    head = entry.rstrip("/")
    return bool(head) and not any(c in head for c in "*?[") and path.startswith(head + "/")


def _covers(path: str, entry: str) -> bool:
    """Does an allowlist ``entry`` (a file, a directory or a glob) hold
    ``path``, or ``path`` (itself possibly a directory) hold ``entry``? Read
    both ways because :func:`outside` and :func:`allowlist_check` compare two
    recorded lists, either of which may name a directory."""
    path, entry = _normal(path), _normal(entry)
    return (path == entry or _matches(path, entry) or _matches(entry, path)
            or _under(path, entry) or _under(entry, path))


def _normal(p: str) -> str:
    """``src/a/../b.py`` is ``src/b.py``: a ``..`` must not carry a path out
    of a directory entry it only names as a prefix. A path that climbs above
    the repository keeps its leading ``..`` and so matches no entry."""
    return posixpath.normpath(p) if p else p


def _designed(board, scope: str) -> bool:
    return any(t.startswith(DESIGN) for t in _comments(board, scope))


def _outside_paths(board, scope: str) -> List[str]:
    out: List[str] = []
    for text in _comments(board, scope):
        if text.startswith(OUTSIDE):
            out += _split(text[len(OUTSIDE):].lstrip(": ").split(" — ", 1)[0])
    return list(dict.fromkeys(out))


def _live_others(board, name: str, epic: str, scope: str) -> List[dict]:
    """Assigned, unclosed, undeferred scopes of the epic other than ``scope``."""
    return [o for o in children(board, name, epic)
            if o.get("id") != scope and is_scope(o) and o.get("assignee")
            and o.get("status") not in ("closed", "deferred")]


def allowlist_check(board, name: str, scope: str) -> dict:
    """The reverse of :func:`outside`, run once ``scope``'s ``DESIGN`` comment
    is written: does its packet allowlist cover a path another live scope
    already recorded with ``OUTSIDE ALLOWLIST``? That scope's worker may be
    editing it, and ``scope``'s worker never calls :func:`outside` for its own
    allowlist, so nothing else would see the two scopes holding one file.
    Writes nothing. ``result`` is ``clear``, ``overlap`` or ``undesigned``
    (``scope`` has no ``DESIGN`` comment yet)."""
    _scope(board, name, scope)
    epic = find_epic(board, name)
    base = {"scope": scope, "allowlist": list(dict.fromkeys(_design_allowlist(board, scope)))}
    if not _designed(board, scope):
        return {**base, "result": "undesigned",
                "why": f"{scope} has no {DESIGN.strip()} comment yet"}
    shared_set = _planner_globs(planner_of(board, epic["id"]).get("shared_globs"))
    overlaps = [{"path": p, "scope": o["id"], "assignee": o["assignee"], "entry": e}
                for o in _live_others(board, name, epic["id"], scope)
                for p in _outside_paths(board, o["id"]) for e in base["allowlist"]
                if _covers(p, e) and not _shared(p, shared_set)]
    if overlaps:
        return {**base, "result": "overlap", "overlaps": overlaps,
                "why": "; ".join(f"{o['path']} was recorded outside the allowlist by "
                                 f"{o['scope']} ({o['assignee']})" for o in overlaps)}
    return {**base, "result": "clear"}


def _planner_globs(value) -> List[str]:
    """A planner glob list (``excluded_globs``, ``shared_globs``) as globs:
    a comma/space separated string or a list; ``none`` or nothing is ``[]``."""
    if value is None or (isinstance(value, str) and value.strip().lower() in ("", "none")):
        return []
    return _split(value) if isinstance(value, str) else [_path(g) for g in value if _path(g)]


def shared_globs(board, name: str) -> List[str]:
    """The epic planner's ``shared_globs`` (claunch-wzqg0): files several
    scopes may change at once -- registration lines such as a component
    list or a test CMakeLists. :func:`outside` and :func:`allowlist_check`
    leave them out of overlap and pending; the scope that lands later
    rebases onto the other's lines (integrate's usual conflict handling)."""
    return _planner_globs(planner_of(board, find_epic(board, name)["id"]).get("shared_globs"))


def _shared(path: str, globs: List[str]) -> bool:
    return any(_matches(path, g) for g in globs)


def _others_holding(board, name: str, epic_id: str, scope: str,
                    own: List[str]) -> Tuple[List[dict], List[dict]]:
    """``(overlaps, pending)`` of ``own`` paths against the other live scopes:
    an overlap is a path another assigned, unclosed scope's allowlist covers;
    pending is such a scope with no ``DESIGN`` comment yet, so its allowlist is
    unknown (a held one is not counted, claunch-l2lv8). Shared by
    :func:`outside` and :func:`integrate` (claunch-5yo74)."""
    overlaps, pending = [], []
    for other in (_live_others(board, name, epic_id, scope) if own else []):
        # A held scope with no design is not pending (claunch-l2lv8): its
        # design was given up or a question about it is open, and it starts
        # only once a person releases it -- then its own design and
        # allowlist_check see any overlap. Counting it held every other
        # scope's edit outside its allowlist (sz-m1: 2ne held 44h and 2ok).
        if not _designed(board, other["id"]) and LABEL_HOLD not in _labels(other):
            pending.append({"scope": other["id"], "assignee": other["assignee"]})
        for entry in allowlist_of(board, other["id"]):
            overlaps += [{"path": p, "scope": other["id"], "assignee": other["assignee"],
                          "entry": entry} for p in own if _covers(p, entry)]
    return overlaps, pending


def _excluded_globs(board, epic_id: str, given: Optional[List[str]] = None) -> Tuple[List[str], bool]:
    """``(globs, known)``: the planner's ``excluded_globs`` plus ``given``;
    ``known`` is false when the planner has no such key and none were given."""
    declared = planner_of(board, epic_id).get("excluded_globs")
    globs = [g for g in (given or []) if _path(g)]
    known = declared is not None or bool(globs)
    if declared is not None and str(declared).strip().lower() != "none":
        globs = (_split(declared) if isinstance(declared, str)
                 else [_path(g) for g in declared]) + globs
    return globs, known


def outside(board, name: str, scope: str, paths: List[str], reason: str, *,
            excluded: Optional[List[str]] = None, by: str = "") -> dict:
    """Record a worker's edit of ``paths`` outside ``scope``'s packet
    allowlist (claunch-84jf1, gds6 sz-l86.1: the dodge binding lived in a
    file outside the allowlist and the scope stopped as partial).

    An edit outside the allowlist is a warning, not a refusal (claunch-5yo74,
    user decision th-ed80dc, th-636741): ``result`` is ``recorded`` -- one
    ``OUTSIDE ALLOWLIST`` comment is written and the worker proceeds -- unless
    the edit is one of two things. Only these stop it, with nothing written,
    the worker not editing and the scheduler holding: ``excluded`` (a path
    matches an excluded glob, or lies outside the repository root -- ``..``
    that still climbs after folding, or an absolute path (:func:`_escapes`) --
    reported with the glob ``..``: workers never edit it) and ``overlap``
    (another assigned, unclosed scope's allowlist covers it: a concurrent
    edit). Globs follow gds6 (:func:`glob_re`).

    What used to stop is recorded with a ``warnings`` line instead: ``unknown``
    (the epic's planner has no ``excluded_globs`` and none were given, so only
    a path outside the root is checked; a person records them with
    ``claunch milestone planner --spec <name> --set excluded_globs=<globs|none>``)
    and ``pending`` (another live scope has no ``DESIGN`` comment yet, so its
    allowlist is unknown and may still cover a path; its design's
    :func:`allowlist_check` sees the overlap later).

    The checks run in this order and the first that fires is the answer:
    ``excluded``, ``overlap``.

    A path matching the planner's ``shared_globs`` (claunch-wzqg0, user
    decision shelter-zero-2 th-6d7a4d option A) is shared: it is left out of
    ``overlap`` and recorded with the others, marked ``(shared: ...)`` in the
    comment. ``excluded`` comes first: a path both excluded and shared is
    excluded."""
    row = _scope(board, name, scope)
    if row.get("status") == "closed":
        raise MilestoneError(f"{scope}: already closed")
    files = list(dict.fromkeys(p for p in (_path(x) for x in paths) if p))
    if not files:
        raise MilestoneError("outside: --paths names the files outside the allowlist")
    if not str(reason or "").strip():
        raise MilestoneError("outside: --reason says why the scope needs them")
    epic = find_epic(board, name)
    globs, known = _excluded_globs(board, epic["id"], excluded)
    base = {"scope": scope, "paths": files, "excluded_globs": globs}
    warnings = _allow_warnings(board, scope)
    if not known:
        warnings.append(
            f"no excluded globs known: {epic['id']}'s planner has no excluded_globs "
            "and none were given (--excluded); only a path outside the repository "
            f"root was checked. A person records them with 'claunch milestone planner "
            f"--spec {name} --set excluded_globs=<globs|none> --by <you>'")
    hits = [{"path": p, "glob": ".."} for p in files if _escapes(p)]
    hits += [{"path": p, "glob": g} for p in files if not _escapes(p)
             for g in globs if _matches(p, g)]
    if hits:
        if warnings:
            base["warnings"] = warnings
        return {**base, "result": "excluded", "excluded": hits,
                "why": "workers never edit " + ", ".join(h["path"] for h in hits)}
    shared_set = _planner_globs(planner_of(board, epic["id"]).get("shared_globs"))
    shared = [p for p in files if _shared(p, shared_set)]
    own = [p for p in files if p not in shared]
    base["shared"] = shared
    overlaps, pending = _others_holding(board, name, epic["id"], scope, own)
    if overlaps:
        if warnings:
            base["warnings"] = warnings
        return {**base, "result": "overlap", "overlaps": overlaps,
                "why": "; ".join(f"{o['path']} is in {o['scope']}'s allowlist "
                                 f"({o['assignee']})" for o in overlaps)}
    if pending:
        warnings.append("allowlist not yet recorded (no DESIGN comment) for "
                        + ", ".join(f"{o['scope']} ({o['assignee']})" for o in pending)
                        + "; recorded anyway, its design checks the overlap later")
    if warnings:
        base["warnings"] = warnings
    who = f" (by {by})" if by else ""
    mark = f" (shared: {', '.join(shared)})" if shared else ""
    board.comment(scope, f"{OUTSIDE}: {', '.join(files)} — {reason.strip()}{mark}{who}")
    return {**base, "result": "recorded"}


def _full_head(board, name: str, head: str) -> str:
    """``head`` as the 40-digit sha the planner's repo resolves it to, so the
    request line names the HEAD the way :func:`heads` reads it
    (claunch-f92qg review of dbdb60f93: ``confirm --head`` takes a short
    sha). Unchanged when it is empty or the repo cannot resolve it."""
    head = str(head or "").strip()
    if not head or re.fullmatch(r"[0-9a-f]{40}", head):
        return head
    try:
        repo = str(planner_of(board, find_epic(board, name)["id"]).get("repo") or "")
        if not repo:
            return head
        full = _git(repo, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}",
                    check=False).stdout.strip()
    except (MilestoneError, OSError):
        return head
    return full if re.fullmatch(r"[0-9a-f]{40}", full) else head


def request_confirm(board, name: str, head: str = "") -> dict:
    """Ask for the human check once every scope is closed. Refused while any
    scope is open -- deferred and decision-wait scopes included -- and, when
    the epic records a ``build_command``, while the engine build at ``head``
    has not passed (:func:`build_line`). The request names the build: passed,
    or ``build not run`` for an epic with no build command. Asked again at
    a new ``head`` (the newest request is the one the card reads).

    The request also names the verify items (:func:`play_summary`, a
    ``- play:`` line after the build line) and the answer carries them as
    ``play``. Open items are a warning, never a refusal (claunch-hj97k.2,
    user decision th-636741 [27]); a waived item is not counted."""
    st = state(board, name)
    if st["next"] != "confirm":
        raise MilestoneError(
            f"milestone {name} is {st['next']!r}: the check is requested only "
            "when every scope is closed and the check is open "
            f"(deferred {st['deferred']}, decision {st['decision']}, "
            f"active {st['active']}, blocked {st['blocked']}, ready {st['ready']})")
    head = _full_head(board, name, head)
    play = play_summary(board, name)
    line = (f"{CONFIRM_REQUESTED} @ {head}".rstrip(" @") + "\n"
            + build_line(board, name, head) + "\n" + play["line"])
    # Once per HEAD: after 「문제 있음」 the follow-up scope moves the
    # integration HEAD, and the card must show the new HEAD's build line
    # (claunch-f92qg). Without a head the request is made once.
    asked = [t for t in _comments(board, st["check"]) if t.startswith(CONFIRM_REQUESTED)]
    if not any(t.split("\n", 1)[0] == line.split("\n", 1)[0] for t in asked) \
            and not (asked and not head):
        board.comment(st["check"], line)
        return {"check": st["check"], "requested": True, "play": play}
    return {"check": st["check"], "requested": False, "play": play}


# --------------------------------------------------------------------------- #
# the human check as a record (claunch-f92qg)
# --------------------------------------------------------------------------- #
#
# A person approves the play check on the Fleet card, bound to the two HEADs
# they looked at. Closing the chore by hand is not an approval: ``land``
# reads the approval record, merges once per approval id, and closes the
# chore itself when master holds the result. The board comments are the
# record; nothing here parses a chat message.

CONFIRM_APPROVED = "CONFIRM APPROVED"
CONFIRM_LANDED = "CONFIRM LANDED"
CONFIRM_LAND_FAILED = "CONFIRM LAND FAILED"
CONFIRM_PROBLEM = "CONFIRM PROBLEM"
#: The one kind of human step this module records so far. hold decisions,
#: push pending and PR merges share the record's shape later (other kinds).
KIND_CHECK = "milestone-check"
#: Where a person approves. Said in every refusal a shell or a session meets.
APPROVE_WHERE = "승인은 대시보드 Fleet 창에서만 한다(세션·MCP·셸 CLI 로는 승인할 수 없다)"
_APPROVED_LINE = re.compile(rf"^{CONFIRM_APPROVED} (\S+)")
_LANDED_LINE = re.compile(rf"^{CONFIRM_LANDED} (\S+) ([0-9a-f]{{40}})")
_FAILED_LINE = re.compile(rf"^{CONFIRM_LAND_FAILED} (\S+): (.*)", re.S)
_PROBLEM_LINE = re.compile(rf"^{CONFIRM_PROBLEM} @ (\S*) -> (\S+): (.*)", re.S)
_REQUESTED_LINE = re.compile(rf"^{CONFIRM_REQUESTED} @ ([0-9a-f]{{7,40}})")
_FIELD = re.compile(r"^- ([a-z ]+): (.*)$", re.M)


class StaleHeads(MilestoneError):
    """The HEADs a person looked at are not the ones there now. ``current``
    holds the new ``{integration_head, master_head}``."""

    def __init__(self, message: str, current: dict):
        super().__init__(message)
        self.current = current


def approval_id(head: str, master: str) -> str:
    """One id per (integration HEAD, master HEAD): approving the same pair
    twice is the same approval."""
    return f"ca-{head[:12]}-{master[:12]}"


#: The approval ledger's file name under the launcher home (claunch-6swj3).
APPROVAL_LEDGER = "milestone-approvals.jsonl"


def approval_ledger():
    """Where :func:`approve_check` records each approval besides the board
    comment: ``<base home>/milestone-approvals.jsonl``. A ``CONFIRM
    APPROVED`` comment counts only with a matching line here, so one typed
    by hand (``claunch beads comments add``, whose ``--author`` is any
    string) approves nothing (claunch-6swj3).

    The base home, not the instance's daemon dir: the Fleet card's daemon
    spawns the launch's sessions (``fleet_api`` via ``spawn_child_as_person``),
    so the scheduler that calls :func:`land` runs on that machine, and every
    daemon instance of one machine shares this file. A ``land`` on another
    machine does not see it and holds, saying so.

    Every session runs as the same OS user, so a session could still write
    this file directly; only the rules forbid it."""
    from pathlib import Path
    from .daemon import paths
    return Path(paths.base_home()) / APPROVAL_LEDGER


def _ledger_keys(ledger) -> set:
    """``(check, approval id, integration head, master head)`` of every line
    in ``ledger`` (a path; missing or unreadable reads as empty -- no
    approval counts, the safe side). Lines that do not parse are skipped."""
    out: set = set()
    try:
        text = open(ledger, encoding="utf-8").read()
    except OSError:
        return out
    for line in text.splitlines():
        try:
            row = json.loads(line)
            out.add((str(row["check"]), str(row["approval"]),
                     str(row["integration_head"]), str(row["master_head"])))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def _record_approval(ledger, *, check: str, aid: str, head: str, master: str,
                     by: str) -> None:
    from pathlib import Path
    path = Path(ledger)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"check": check, "approval": aid, "integration_head": head,
           "master_head": master, "by": by,
           "at": datetime.now().astimezone().isoformat(timespec="seconds")}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _seal(rec: dict, check: str, ledger=None) -> dict:
    """Keep in ``rec["approvals"]`` only the approvals the ledger holds;
    the rest go to ``rec["unsealed"]`` (comments the approval API did not
    write). Landings and failures of unsealed approvals are dropped too."""
    keys = _ledger_keys(approval_ledger() if ledger is None else ledger)
    sealed, unsealed = [], []
    for a in rec["approvals"]:
        key = (check, a["id"], a["integration_head"], a["master_head"])
        (sealed if key in keys else unsealed).append(a)
    ids = {a["id"] for a in sealed}
    rec["approvals"], rec["unsealed"] = sealed, unsealed
    rec["landed"] = {k: v for k, v in rec["landed"].items() if k in ids}
    rec["failed"] = {k: v for k, v in rec["failed"].items() if k in ids}
    return rec


def _same_commit(a: str, b: str) -> bool:
    """Two sha spellings (7-40 hex digits) of one commit: one is a prefix of
    the other."""
    a, b = a.strip().lower(), b.strip().lower()
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def _fields(text: str) -> Dict[str, str]:
    return {k.strip(): v.strip() for k, v in _FIELD.findall(text)}


def _check_records(texts: List[str]) -> dict:
    """What the check chore's comments say: the request's HEAD and build
    line, the approvals (oldest first), the landings and failures by
    approval id, and the problems reported."""
    out: dict = {"requested_head": "", "requested_build": "", "requested_play": "",
                 "approvals": [], "landed": {}, "failed": {}, "problems": []}
    for t in texts:
        m = _REQUESTED_LINE.match(t)
        if m or t.startswith(CONFIRM_REQUESTED):
            out["requested_head"] = m.group(1) if m else out["requested_head"]
            b = re.search(r"^- build: (.*)$", t, re.M)
            out["requested_build"] = b.group(1).strip() if b else ""
            p = re.search(r"^- play: (.*)$", t, re.M)
            out["requested_play"] = p.group(1).strip() if p else ""
            continue
        m = _APPROVED_LINE.match(t)
        if m:
            f = _fields(t)
            out["approvals"].append({"id": m.group(1),
                                     "integration_head": f.get("integration head", ""),
                                     "master_head": f.get("master", ""),
                                     "by": f.get("by", ""), "build": f.get("build", ""),
                                     "mode": f.get("mode", "")})
            continue
        m = _LANDED_LINE.match(t)
        if m:
            out["landed"][m.group(1)] = m.group(2)
            continue
        m = _FAILED_LINE.match(t)
        if m:
            out["failed"][m.group(1)] = m.group(2).strip()
            continue
        m = _PROBLEM_LINE.match(t)
        if m:
            out["problems"].append({"head": m.group(1), "scope": m.group(2),
                                    "text": m.group(3).strip()})
    return out


def heads(planner: dict, mode: str) -> dict:
    """``{integration_head, master_head, error}`` now, read from the
    planner's repo without fetching. ``error`` names what could not be read
    (the heads are then empty)."""
    repo = str(planner.get("repo") or "")
    branch = str(planner.get("integration_branch") or "")
    out = {"integration_head": "", "master_head": "", "error": ""}
    try:
        if not (repo and branch):
            raise MilestoneError("planner: repo and integration_branch are required")
        sha = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
                   check=False).stdout.strip()
        if not sha:
            raise MilestoneError(f"{repo}: no refs/heads/{branch}")
        out["integration_head"] = sha
        out["master_head"] = base_master(planner, mode, fetch=False)["sha"]
    except (MilestoneError, OSError) as exc:
        out["error"] = str(exc)
    return out


def _build_state(line: str) -> str:
    """``passed`` / ``not-run`` / ``unknown`` from the request's build line.
    ``build not run`` is never read as a pass."""
    if line.startswith("passed"):
        return "passed"
    if line.startswith("build not run"):
        return "not-run"
    return "unknown"


def _check_items(description: str) -> List[str]:
    """The check's items: the chore body's list lines, as written."""
    return [re.sub(r"^\s*(?:[-*]|\d+[.)])\s+(?:\[[ xX]\]\s*)?", "", ln).strip()
            for ln in (description or "").splitlines()
            if re.match(r"^\s*(?:[-*]|\d+[.)])\s+", ln)]


def check_request(board, name: str, *, read_heads=None, ledger=None) -> Optional[dict]:
    """The play check of milestone ``name`` as one structured record, the
    record the Fleet card draws and the MCP tools read (claunch-f92qg).
    None when the milestone has no check chore.

    ``state`` is one of ``scopes-open`` (not every scope is closed),
    ``not-requested`` (no ``CONFIRM REQUESTED`` yet), ``awaiting`` (asked;
    no approval at the HEADs there now), ``approved`` (approved at the HEADs
    there now; the scheduler's land has not merged it yet), ``land-failed``
    (the last land under this approval failed; the chore stays open),
    ``landed`` (master holds it), ``closed-unapproved`` (a person closed the
    chore with no approval record: nothing is merged). ``stale`` is true when
    the newest approval was made at other HEADs than the ones there now.
    A request made at another integration HEAD than the one there now does
    not ask about this HEAD: the state is ``not-requested`` (``request_stale``
    true, ``build.state`` ``stale``) until the scheduler asks again, so an
    old HEAD's build line never stands for the new HEAD (claunch-f92qg
    review). ``read_heads(planner, mode)`` replaces :func:`heads` in tests."""
    epic = find_epic(board, name)
    kids = children(board, name, epic["id"])
    checks = [r for r in kids if is_check(r)]
    if not checks:
        return None
    check = board.show(checks[0]["id"])
    planner = planner_of(board, epic["id"])
    mode = landing_mode(board, epic["id"], planner)["mode"]
    texts = [str(c.get("text") or "") for c in check.get("comments") or []]
    rec = _seal(_check_records(texts), check["id"], ledger)
    now = (read_heads or heads)(planner, mode)
    scopes = [r for r in kids if is_scope(r)]
    closed = [r["id"] for r in scopes if r.get("status") == "closed"]
    split = sorted({p["scope"] for p in rec["problems"]}
                   | {r["id"] for r in scopes if r.get("status") == "deferred"})
    open_scopes = [r["id"] for r in scopes if r.get("status") not in ("closed",)]
    approval = rec["approvals"][-1] if rec["approvals"] else None
    on_master = _on_master(board, epic["id"])
    landed_sha = (rec["landed"].get(approval["id"]) if approval else None) or on_master
    failed = rec["failed"].get(approval["id"]) if approval else None
    current_id = (approval_id(now["integration_head"], now["master_head"])
                  if now["integration_head"] and now["master_head"] else "")
    # In pr mode the merge is the forge's: only the integration HEAD binds.
    stale = bool(approval and current_id and (
        approval["id"] != current_id if mode == "local"
        else approval["integration_head"] != now["integration_head"]))
    # ``confirm --head`` may name the HEAD by a short sha (the request line
    # takes 7-40 hex digits): a prefix of the HEAD there now is that HEAD.
    request_stale = bool(rec["requested_head"] and now["integration_head"]
                         and not _same_commit(rec["requested_head"], now["integration_head"]))
    if landed_sha:
        state = "landed"
    elif open_scopes:
        state = "scopes-open"
    elif not rec["requested_head"] and not any(t.startswith(CONFIRM_REQUESTED) for t in texts):
        state = "not-requested"
    elif request_stale and not (approval and not stale):
        state = "not-requested"
    elif approval and not stale and failed is not None:
        state = "land-failed"
    elif approval and not stale:
        state = "approved"
    elif check.get("status") == "closed":
        state = "closed-unapproved"
    else:
        state = "awaiting"
    build_line_ = rec["requested_build"]
    # The clerk's records of the closed scopes, for the one-pass card
    # (claunch-bf53p): the person reads what the clerk said about each scope
    # before approving, and a stale or held record is named as such.
    ck = clerk_checks(board, name)
    frames = {r["id"]: _frame_of(r, name) for r in scopes if _frame_of(r, name)}
    clerk_scopes = []
    for sid in closed:
        item = (ck.get("scopes") or {}).get(frames.get(sid, ""))
        if isinstance(item, dict):
            clerk_scopes.append({"frame": frames[sid], "kind": item["kind"],
                                 "text": item["text"], "unlock": item["unlock"]})
    return {
        "kind": KIND_CHECK, "id": f"{KIND_CHECK}:{check['id']}", "spec": name,
        "epic": epic["id"], "milestone": str(planner.get("milestone") or ""),
        "check": check["id"], "title": check.get("title") or "",
        "check_status": check.get("status"), "items": _check_items(check.get("description") or ""),
        "integration_branch": str(planner.get("integration_branch") or ""),
        "base_branch": str(planner.get("base_branch") or ""),
        "requested_head": rec["requested_head"],
        "integration_head": now["integration_head"], "master_head": now["master_head"],
        "heads_error": now["error"],
        "landing_mode": mode,
        "effect": ("로컬 master 에 --no-ff 병합(push 하지 않는다)" if mode == "local"
                   else "통합 브랜치를 push 하고 PR 을 연다(병합은 사람이 한다)"),
        "build": {"state": "stale" if request_stale else _build_state(build_line_),
                  "line": build_line_},
        "request_stale": request_stale,
        # The verify items as the request named them, and as they stand now:
        # a check recorded after the request (same HEAD, so no new request)
        # shows in ``play_now`` only (claunch-hj97k.2).
        "requested_play": {"state": _play_state(rec["requested_play"]),
                           "line": rec["requested_play"]},
        "play_now": play_summary(board, name),
        "scopes": {"closed": closed, "split": split, "open": open_scopes,
                   "total": len(scopes)},
        "clerk": {"state": ck.get("state"), "error": ck.get("error"),
                  "plan_revision": ck.get("plan_revision"),
                  "session": ck.get("clerk"), "scopes": clerk_scopes},
        "approval": approval, "approvals": len(rec["approvals"]), "stale": stale,
        "unsealed": len(rec["unsealed"]),
        "result": {"landed": landed_sha or "", "failed": failed or ""},
        "problems": rec["problems"], "state": state,
    }


def closed_unapproved(board, name: str, *, ledger=None) -> Optional[str]:
    """The check chore id when milestone ``name`` reads ``done`` only
    because a person closed the check and nothing landed (no ``CONFIRM
    LANDED``, no ``MILESTONE ON MASTER``) -- with no approval, or with an
    approval that never landed (claunch-f92qg): such a milestone is not
    finished. None otherwise. Reads the board only (no git, and not gds6's
    prerequisites: ``done`` means every scope is closed, which no
    prerequisite verdict changes, and the daemon's queue calls this on its
    tick -- claunch-gf8ex)."""
    st = state(board, name, prereq=PREREQ_NOT_READ)
    if st["next"] != "done" or not st.get("check"):
        return None
    epic = find_epic(board, name)["id"]
    if _on_master(board, epic):
        return None
    rec = _seal(_check_records(_comments(board, st["check"])), st["check"], ledger)
    return None if rec["landed"] else st["check"]


def approve_check(board, name: str, *, head: str, master: str, by: str,
                  build_not_run_ok: bool = False, read_heads=None, ledger=None) -> dict:
    """Record a person's approval of the play check at the HEADs they saw.

    Refused (:class:`StaleHeads`, with the current HEADs) when either HEAD
    moved since; refused while scopes are open, before the check was
    requested, after the milestone landed, and -- unless
    ``build_not_run_ok`` -- when the request says ``build not run``. The same
    pair approved again writes nothing and answers the same id (``again``).
    ``by`` is the server's name for the person, never the request's."""
    if not str(by or "").strip():
        raise MilestoneError("approve: the approver is named by the server")
    rec = check_request(board, name, read_heads=read_heads, ledger=ledger)
    if rec is None:
        raise MilestoneError(f"milestone {name} has no play check")
    if rec["state"] == "landed":
        raise MilestoneError(f"milestone {name} is on master already "
                             f"({rec['result']['landed'][:12]})")
    if rec["state"] == "not-requested" and rec["request_stale"]:
        raise StaleHeads(f"확인 요청은 통합 HEAD {rec['requested_head'][:12]} 에서 나왔고 지금은 "
                         f"{rec['integration_head'][:12]} 다 — 새 HEAD 의 빌드와 요청을 기다린 뒤 "
                         "다시 확인해 주세요",
                         {"integration_head": rec["integration_head"],
                          "master_head": rec["master_head"]})
    if rec["state"] in ("scopes-open", "not-requested"):
        raise MilestoneError(f"milestone {name}: the play check is {rec['state']}")
    if rec["heads_error"]:
        raise MilestoneError(f"the HEADs cannot be read now: {rec['heads_error']}")
    current = {"integration_head": rec["integration_head"], "master_head": rec["master_head"]}
    if head != current["integration_head"] or master != current["master_head"]:
        moved = [w for w, a, b in (("통합 HEAD", head, current["integration_head"]),
                                   ("master HEAD", master, current["master_head"])) if a != b]
        raise StaleHeads(f"{' · '.join(moved)} 가 확인한 뒤 움직였다 — 다시 확인해 주세요", current)
    if rec["build"]["state"] != "passed" and not build_not_run_ok:
        raise MilestoneError("the request says the build was not run: confirm that "
                             "you approve without an engine build")
    aid = approval_id(head, master)
    if rec["approval"] and rec["approval"]["id"] == aid:
        return {"approval": aid, "again": True, "check": rec["check"]}
    # The ledger line first: a comment without one approves nothing, a line
    # without its comment is never read (both are needed).
    _record_approval(approval_ledger() if ledger is None else ledger, check=rec["check"],
                     aid=aid, head=head, master=master, by=by.strip())
    board.comment(rec["check"],
                  f"{CONFIRM_APPROVED} {aid}\n- integration head: {head}\n- master: {master}\n"
                  f"- mode: {rec['landing_mode']}\n- build: {rec['build']['line'] or '-'}\n"
                  f"- by: {by.strip()}")
    return {"approval": aid, "again": False, "check": rec["check"]}


def report_problem(board, name: str, *, text: str, by: str, read_heads=None) -> dict:
    """「문제 있음」: a follow-up scope under the epic for what the person
    found, and the check made to wait on it -- the scheduler's partial split
    (``claunch beads create --parent <epic>`` then ``dep add <check> <new>``).
    The check stays open; the next confirm asks again at the new HEAD."""
    body = str(text or "").strip()
    if not body:
        raise MilestoneError("problem: say what is wrong")
    if not str(by or "").strip():
        raise MilestoneError("problem: the reporter is named by the server")
    rec = check_request(board, name, read_heads=read_heads)
    if rec is None:
        raise MilestoneError(f"milestone {name} has no play check")
    if rec["state"] == "landed":
        raise MilestoneError(f"milestone {name} is on master already")
    title = body.splitlines()[0][:80]
    new = board.create(f"한 판 확인 후속: {title}", parent=rec["epic"],
                       labels=[f"spec:{name}"],
                       description=(f"## 목표\n한 판 확인({rec['check']})에서 나온 문제를 고친다.\n\n"
                                    f"## 문제\n{body}\n\n## 출처\n{by.strip()} — 확인 HEAD "
                                    f"{rec['integration_head'] or rec['requested_head'] or '?'}"))
    board.dep_add(rec["check"], new)
    board.comment(rec["check"], f"{CONFIRM_PROBLEM} @ {rec['integration_head']} -> {new}: "
                                f"{body} (by {by.strip()})")
    return {"scope": new, "check": rec["check"]}


# --------------------------------------------------------------------------- #
# a user's addition request (claunch-pirmt, milestone-request-v2)
# --------------------------------------------------------------------------- #
#
# A person writes to the scheduler's thread: "add this to the milestone".
# The side run milestone-request-v2 asks them whether it is in the
# milestone's scope. An in-scope request becomes a DIRECT scope at once --
# no planner frame (the user's decision, th-9914f6 m-3bc941f8): a task under
# the epic labelled ``scope:direct`` and ``request:<key>``, the check made to
# wait on it. milestone-scope-v2 skips the planner's design for such a scope
# and builds from its body (a frameless scope would otherwise stop at design
# with exit 64, claunch-pirmt MEASURED M4a). The epic's comments are the
# record, one key per request:
#
#   MILESTONE REQUEST <key> OPEN        - thread / - by / - text
#   MILESTONE REQUEST <key> ENDED <how> - reason / - scope
#
# ``how`` is one of :data:`REQUEST_ENDS`. A key is opened once: the same
# request sent twice answers the first record. A key makes one scope: the
# scope carries ``request:<key>``, so a confirm that crashed between the
# create and the ENDED comment finds it instead of making a second; and a
# frame named with the answer whose scope was imported already
# (``spec:<name>:<frame>``; bd keeps no external ref unique, M3) is used
# instead of a new one.

REQUEST = "MILESTONE REQUEST"
#: The label of a scope made from a request, with no planner frame.
LABEL_DIRECT = "scope:direct"
#: How a request ends. Only ``scoped`` made (or found) a scope; every other
#: end tells the requester's thread so in one line (:func:`request_notice`).
REQUEST_ENDS = ("scoped", "out", "cancelled", "withdrawn", "expired")
#: Hours a request waits for the requester's answer, by default.
REQUEST_DEADLINE_HOURS = 48
_REQUEST_LINE = re.compile(rf"^{REQUEST} (\S+) (OPEN|ENDED)\b ?(\S*)")


def request_key(text: str) -> str:
    """The key of a request's text: the same words (whitespace aside) are
    the same request."""
    import hashlib
    norm = " ".join(str(text or "").split())
    if not norm:
        raise MilestoneError("request: say what to add")
    return "mr-" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def is_direct(row: dict) -> bool:
    """A scope made from a request, with no planner frame (scope:direct)."""
    return LABEL_DIRECT in _labels(row)


def _request_fields(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    lines = text.split("\n")[1:]
    for i, ln in enumerate(lines):
        m = re.match(r"^- ([a-z]+): ?(.*)$", ln)
        if not m:
            continue
        if m.group(1) == "text":  # the request's own words run to the end
            out["text"] = "\n".join([m.group(2), *lines[i + 1:]]).strip()
            break
        out[m.group(1)] = m.group(2).strip()
    return out


def requests(board, name: str, *, now: Optional[float] = None,
             deadline_hours: float = REQUEST_DEADLINE_HOURS) -> List[dict]:
    """Every request of milestone ``name``, oldest first, as the epic's
    comments record them. ``state`` is ``open`` or ``ended``; ``expired`` is
    true for an open request opened more than ``deadline_hours`` ago (a
    comment with no time never expires). Reads only."""
    epic = find_epic(board, name)
    recs: Dict[str, dict] = {}
    for c in board.show(epic["id"]).get("comments") or []:
        text = str(c.get("text") or "")
        m = _REQUEST_LINE.match(text)
        if not m:
            continue
        key, verb, arg = m.groups()
        f = _request_fields(text)
        if verb == "OPEN":
            if key not in recs:
                recs[key] = {"key": key, "state": "open", "thread": f.get("thread", ""),
                             "by": f.get("by", ""), "text": f.get("text", ""),
                             "scope": "", "how": "", "reason": "",
                             "opened_at": _when(c.get("created_at"))}
            continue
        rec = recs.get(key)
        if rec is not None and rec["state"] != "ended":
            rec.update(state="ended", how=arg, reason=f.get("reason", ""),
                       scope=f.get("scope", ""))
    now = datetime.now().timestamp() if now is None else now
    out = []
    for rec in recs.values():
        opened = rec["opened_at"]
        rec["expires_at"] = opened + deadline_hours * 3600 if opened is not None else None
        rec["expired"] = bool(rec["state"] != "ended" and rec["expires_at"] is not None
                              and now >= rec["expires_at"])
        out.append(rec)
    return out


def _request(board, name: str, key: str, **kw) -> dict:
    for rec in requests(board, name, **kw):
        if rec["key"] == key:
            return rec
    raise MilestoneError(f"milestone {name}: no request {key}")


def request_notice(rec: dict) -> str:
    """The one line the requester's thread gets when the request ends."""
    if rec.get("how") == "scoped":
        return f"요청 {rec['key']} 는 범위 {rec['scope']} 가 되었다."
    return f"요청 {rec['key']} 는 범위가 되지 않고 끝났다({rec.get('how')}): {rec.get('reason') or '-'}"


def open_request(board, name: str, *, text: str, thread: str, by: str,
                 key: str = "") -> dict:
    """Record a request once. ``opened`` is false when the key is on the
    epic already (the same request sent again): nothing is written and
    ``request`` is the first record, ended or not."""
    body = str(text or "").strip()
    if not body:
        raise MilestoneError("request: say what to add")
    key = (key or "").strip() or request_key(body)
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", key):
        raise MilestoneError(f"request key {key!r}: letters, digits and . _ : - only")
    for rec in requests(board, name):
        if rec["key"] == key:
            return {"key": key, "opened": False, "request": rec}
    epic = find_epic(board, name)
    board.comment(epic["id"], f"{REQUEST} {key} OPEN\n- thread: {thread.strip() or '-'}\n"
                              f"- by: {by.strip() or '-'}\n- text: {body}")
    return {"key": key, "opened": True, "request": _request(board, name, key)}


def end_request(board, name: str, key: str, how: str, *, reason: str = "",
                scope: str = "") -> dict:
    """End a request. ``ended`` is false when it had ended already (nothing
    written). ``notice`` is the line for the requester's thread."""
    if how not in REQUEST_ENDS:
        raise MilestoneError(f"request end {how!r}: one of {', '.join(REQUEST_ENDS)}")
    if how == "scoped" and not scope:
        raise MilestoneError("request end scoped: name the scope")
    if how != "scoped" and not str(reason or "").strip():
        raise MilestoneError(f"request end {how}: say why (the requester reads it)")
    rec = _request(board, name, key)
    if rec["state"] == "ended":
        return {"key": key, "ended": False, "request": rec, "notice": request_notice(rec)}
    epic = find_epic(board, name)
    lines = [f"{REQUEST} {key} ENDED {how}"]
    if reason:
        lines.append(f"- reason: {' '.join(reason.split())}")
    if scope:
        lines.append(f"- scope: {scope}")
    board.comment(epic["id"], "\n".join(lines))
    rec = _request(board, name, key)
    return {"key": key, "ended": True, "request": rec, "notice": request_notice(rec)}


def _request_scope(board, name: str, epic: str, key: str, frame: str) -> List[str]:
    """Scopes that already stand for this request: one labelled
    ``request:<key>`` (made by an earlier confirm), or one whose external ref
    names ``frame`` (imported). Ids in order; the first is used."""
    ref = f"spec:{name}:{frame}" if frame else ""
    return sorted(str(r["id"]) for r in children(board, name, epic)
                  if is_scope(r) and (f"request:{key}" in _labels(r)
                                      or (ref and str(r.get("external_ref") or "") == ref)))


def confirm_request(board, name: str, key: str, verdict: str, *, title: str = "",
                    paths=(), frame: str = "", reason: str = "") -> dict:
    """Record the requester's answer and end the request.

    ``out``: ``ENDED out`` and nothing else -- no scope, no session, no run.
    ``in``: a direct scope (:data:`LABEL_DIRECT`) under the epic, the check
    made to wait on it, then ``ENDED scoped``. ``paths`` -- the files and
    directories the request will touch, required -- become the scope's
    allowlist: a ``DESIGN direct`` comment with one ``허용 파일:`` line, read
    by :func:`outside` for overlaps and by :func:`integrate`, which fails a
    result that reaches past it (no planner packet stands for the scope). A scope that already stands
    for the request (:func:`_request_scope`) is used instead; ``duplicates``
    names further ones (none is made). ``result`` is ``out``, ``scoped`` or
    ``ended`` (it had ended before: nothing written)."""
    rec = _request(board, name, key)
    if rec["state"] == "ended":
        return {"key": key, "result": "ended", "request": rec, "notice": request_notice(rec)}
    if verdict == "out":
        done = end_request(board, name, key, "out", reason=reason or "마일스톤 범위 밖")
        return {"key": key, "result": "out", "request": done["request"],
                "notice": done["notice"]}
    if verdict != "in":
        raise MilestoneError(f"request verdict {verdict!r}: in or out")
    epic = find_epic(board, name)["id"]
    if _on_master(board, epic):
        raise MilestoneError(f"milestone {name} is on master already: a request cannot "
                             "join it (end it as out or cancelled)")
    allow = list(dict.fromkeys(_split(" ".join(paths or []))))
    found = _request_scope(board, name, epic, key, frame.strip())
    if not found and not allow:
        raise MilestoneError(f"request {key}: name the files or directories it will "
                             "touch (--paths): they are the direct scope's allowlist")
    created = False
    if found:
        scope = found[0]
    else:
        checks = [r["id"] for r in children(board, name, epic) if is_check(r)]
        head = (title or (rec["text"].splitlines()[0] if rec["text"] else key)).strip()[:80]
        scope = board.create(
            f"추가 요청: {head}", parent=epic,
            labels=[f"spec:{name}", LABEL_DIRECT, f"request:{key}"],
            description=(f"## 목표\n{rec['text']}\n\n"
                         f"## 설계\ngds6 프레임 없음({LABEL_DIRECT}, 요청 키 {key}). 이 "
                         "본문이 명세다 — milestone-scope-v2 는 gds6 design 을 부르지 않는다. "
                         "같은 내용이 뒤에 gds6 프레임으로 import 되면 범위가 둘이 된다.\n\n"
                         f"## 건드릴 파일\n허용 파일: {', '.join(allow)}\n\n"
                         f"## 출처\n사용자 추가 요청 {key} (thread {rec['thread'] or '-'}, "
                         f"by {rec['by'] or '-'})"))
        board.comment(scope, f"{DESIGN} direct @ 기준 커밋 없음\n"
                             f"- gds6 프레임 없음({LABEL_DIRECT}, 요청 키 {key})\n"
                             f"허용 파일: {', '.join(allow)}")
        for check in checks:
            board.dep_add(check, scope)
        created = True
    done = end_request(board, name, key, "scoped", scope=scope,
                       reason=(f"gds6 프레임 없음({LABEL_DIRECT}, 요청 키 {key})" if created
                               else "이미 있는 범위"))
    return {"key": key, "result": "scoped", "scope": scope, "created": created,
            "duplicates": found[1:], "request": done["request"], "notice": done["notice"]}


def poll_request(board, name: str, key: str, *, now: Optional[float] = None,
                 deadline_hours: float = REQUEST_DEADLINE_HOURS) -> dict:
    """Where a request stands: ``ended`` (with its notice), ``expired`` (an
    open request past the deadline, ended here) or ``open``."""
    rec = _request(board, name, key, now=now, deadline_hours=deadline_hours)
    if rec["state"] == "ended":
        return {"key": key, "result": "ended", "request": rec, "notice": request_notice(rec)}
    if rec["expired"]:
        done = end_request(board, name, key, "expired",
                           reason=f"{deadline_hours:g}시간 안에 답이 오지 않았다")
        return {"key": key, "result": "expired", "request": done["request"],
                "notice": done["notice"]}
    return {"key": key, "result": "open", "request": rec}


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


class SetupFailed(MilestoneError):
    """The repository's worktree create hook failed (or cannot be read) for a
    checkout the scheduler makes: the environment, never a scope's failure
    (claunch-7rmck)."""


def _checkout(cwd: str, path: str, branch: str, *, purpose: str, start: str = "",
              detach: bool = False, name: str = "", scope: Optional[str] = None,
              owner: Optional[str] = None, plain: bool = False,
              named: bool = False) -> str:
    """Make a checkout of the repository of ``cwd`` through
    :func:`worktree.create` (claunch-t9ska.3), the one way claunch makes a
    checkout: the repository's create hook or clone block when it has one,
    a creation record (owner, purpose, scope) in either case. ``path`` is
    where (empty: :func:`worktree.checkout_path` for ``purpose``), ``name``
    the checkout's name (default: the directory name). ``branch`` is checked
    out as it stands when it exists, cut from ``start`` otherwise;
    ``detach`` checks the commit ``start`` out without a branch; ``plain``
    makes it with ``git worktree add`` only (a checkout only git reads). A failure of
    a hook or clone block raises :class:`SetupFailed` (the environment, never
    a scope's failure, claunch-7rmck); any other failure
    :class:`MilestoneError`. ``named``: ``path`` is the one a person or the
    planner gave (``worktree.create``'s ``named_path``, claunch-t9ska.12) --
    :func:`ensure_worktree` (the integration checkout) and
    :func:`verify_checkout` only. Answers
    the checkout's path."""
    from pathlib import Path

    from . import worktree as worktree_mod

    root = worktree_mod.repo_root(cwd)
    if root is None:
        raise MilestoneError(f"{cwd}: not in a git repository")
    name = name or os.path.basename(os.path.normpath(path))
    try:
        made = worktree_mod.create(
            Path(root), name, start=start, path=Path(path) if path else None,
            detach=detach, purpose=purpose, owner=owner, scope=scope, plain=plain,
            branch=None if detach or branch == name else branch,
            named_path=named and bool(path))
    except worktree_mod.WorktreeError as exc:
        cfg = worktree_mod.load_config(Path(root))
        if not plain and (cfg.kind or cfg.error):
            raise SetupFailed(str(exc)) from None
        raise MilestoneError(str(exc)) from None
    return str(made.path)


def _cow_root(cwd: str):
    """The repository root of ``cwd`` when its create hook block-clones
    (``cow: true``), else None."""
    from . import worktree as worktree_mod

    root = worktree_mod.repo_root(cwd)
    hook, _ = worktree_mod.load_create_hook(root) if root else (None, "")
    return root if hook is not None and hook.cow else None


def _volume(path: str):
    """The device id of the volume ``path`` is (or would be) on: of its
    nearest existing ancestor."""
    p = os.path.abspath(path)
    while not os.path.exists(p):
        up = os.path.dirname(p)
        if up == p:
            break
        p = up
    return os.stat(p).st_dev


def _temp_path(cwd: str, kind: str) -> Tuple[str, dict]:
    """Where a temporary checkout (``kind`` ``c`` candidate, ``b`` base,
    ``l`` landing) of the repository of ``cwd`` goes: :func:`worktree.temp_path`."""
    from . import worktree as worktree_mod

    return worktree_mod.temp_path(cwd, kind)


def _temp_checkout(cwd: str, path: str, at: str, *, plain: bool = False) -> None:
    """A temporary detached checkout of the full SHA ``at`` at ``path``
    (:func:`_checkout`, purpose ``temp``: the creation record names this
    process, so :func:`worktree_remove.reap_temp` takes it if the run dies).
    ``plain``: ``git worktree add`` only, for a checkout only git reads."""
    from . import worktree as worktree_mod

    _checkout(cwd, path, at, purpose=worktree_mod.PURPOSE_TEMP, start=at, detach=True,
              plain=plain)


def _drop_checkout(cwd: str, path: str) -> None:
    """The creator's removal of its temporary checkout at the end of its run
    (I12), through the one removal (claunch-t9ska.4): changes discarded, a
    link never followed. A directory git does not list (a checkout that was
    never made whole) is deleted the same way."""
    from pathlib import Path

    from . import worktree as worktree_mod
    from . import worktree_remove

    if worktree_mod._registered(Path(cwd), Path(path)):
        worktree_remove.remove(cwd, path, explicit=True, force=True)
    elif os.path.lexists(path):
        worktree_remove.delete_directory(path)
    _git(cwd, "worktree", "prune", check=False)


def ensure_worktree(planner: dict, path: str, *, start: str = "") -> dict:
    """The scheduler's own worktree of the integration branch, at ``path``,
    from the planner's ``repo``. The branch starts at ``start`` (the batch's
    base master, :func:`base_master` -- the remote's in pr mode) or else at
    ``base_branch`` when it does not exist yet. An existing worktree there is
    kept when it holds the branch.

    When the repository's create hook block-clones (``cow: true``) and
    ``path`` is on another volume, the worktree is made at
    ``<worktrees_dir>/integration-<branch>`` instead -- the clone works only
    on the repository's volume -- and the answer's ``worktree`` (with
    ``moved_from``) says so (claunch-f0rjn)."""
    repo, branch, base = (str(planner.get(k) or "") for k in
                          ("repo", "integration_branch", "base_branch"))
    if not (repo and branch and base):
        raise MilestoneError("planner: repo, integration_branch and base_branch "
                             "are required")
    path = os.path.abspath(path)
    moved_from = ""
    root = _cow_root(repo)
    if root is not None and not (os.path.isdir(path) and os.listdir(path)) \
            and _volume(path) != _volume(str(root)):
        # A block-cloning hook works only on the repository's volume
        # (claunch-f0rjn): the worktree goes beside the repository's own
        # claunch worktrees, and the answer names where.
        from . import worktree as worktree_mod

        wdir = worktree_mod.worktrees_dir(root)
        wdir.mkdir(parents=True, exist_ok=True)
        worktree_mod.hide_worktrees(root)
        moved_from = path
        path = str(wdir / ("integration-" + re.sub(r"[^A-Za-z0-9._-]+", "-", branch)))
    if os.path.isdir(path) and os.listdir(path):
        have = _git(path, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
        if have != branch:
            raise MilestoneError(f"{path}: exists and is not a worktree of {branch} "
                                 f"(HEAD {have or 'detached/none'})")
        created = False
    else:
        exists = _git(repo, "rev-parse", "--verify", "--quiet",
                      f"refs/heads/{branch}", check=False).returncode == 0
        # The repository's create hook makes it, as for any claunch worktree:
        # the engine build runs here (claunch-7rmck).
        # The planner's path as given (I6); one moved beside the repository's
        # worktrees for a block clone is claunch's choice, not a named one.
        path = _checkout(repo, path, branch, purpose="integration",
                         start="" if exists else (start or base), named=not moved_from)
        created = True
    head = _git(path, "rev-parse", "HEAD").stdout.strip()
    return {"worktree": path, "branch": branch, "head": head, "created": created,
            **({"moved_from": moved_from} if moved_from else {})}


# --------------------------------------------------------------------------- #
# a worker's scope checkout (claunch-l3pur.1): made where the integration
# checkout is (the create hook, its volume), removed when the scope is done
# --------------------------------------------------------------------------- #

#: The owner record scope checkouts carried in their git admin directory
#: before the creation record held owner and scope (claunch-t9ska.3): read
#: for a checkout made then, never written.
SCOPE_OWNER = "claunch-scope-owner.json"  # worktree_remove.SCOPE_OWNER reads the same


def scope_dir_name(issue: str) -> str:
    """``scope-<issue>``: the checkout's directory name."""
    return "scope-" + re.sub(r"[^A-Za-z0-9._-]+", "-", str(issue))


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _common_dir(path: str) -> str:
    return _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir",
                check=False).stdout.strip()


def _scope_owner(path: str) -> Optional[dict]:
    """``{session, scope, at}`` of the scope checkout at ``path``: from its
    creation record (owner, scope), else the legacy :data:`SCOPE_OWNER`;
    None when neither says."""
    from pathlib import Path

    from . import worktree as worktree_mod

    record = worktree_mod._read_record(Path(path))
    if record.get("purpose") == worktree_mod.PURPOSE_SCOPE:
        return {"session": str(record.get("owner") or ""), "scope": str(record.get("scope") or ""),
                "at": str(record.get("claimed_at") or record.get("created_at") or "")}
    if record.get("purpose") == worktree_mod.PURPOSE_WORKER:
        return {"session": str(record.get("owner") or ""), "scope": str(record.get("scope") or ""),
                "at": str(record.get("claimed_at") or record.get("created_at") or ""),
                "worker": str(record.get("worker") or ""), "purpose": worktree_mod.PURPOSE_WORKER}
    admin = worktree_mod._admin_dir(Path(path))
    try:
        with open(os.path.join(str(admin), SCOPE_OWNER), encoding="utf-8") as f:
            legacy = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    return legacy if isinstance(legacy, dict) else None


def _claim_scope(path: str, issue: str, session: str) -> dict:
    """Make the creation record of the scope checkout at ``path`` name
    ``session`` and ``issue`` (a reuse: the checkout is this run's now). A
    checkout made before the record existed gets one, holding only that."""
    from pathlib import Path

    from . import worktree as worktree_mod

    at = datetime.now().astimezone().isoformat(timespec="seconds")
    record = worktree_mod._read_record(Path(path)) or {"mode": "", "adopted": True}
    record.update({"purpose": worktree_mod.PURPOSE_SCOPE, "owner": session,
                   "scope": issue, "claimed_at": at})
    worktree_mod._write_record(Path(path), record)
    return {"session": session, "scope": issue, "at": at}


def worker_dir_name(worker: str) -> str:
    """``w-<worker>``: the directory name of a worker's fixed checkout
    (claunch-xneb1.1), under ``<worktrees_dir>/sc`` beside the scope ones."""
    return "w-" + re.sub(r"[^A-Za-z0-9._-]+", "-", str(worker))


def worker_checkout_path(repo: str, worker: str) -> str:
    """Where the fixed checkout of ``worker`` is: ``<worktrees_dir>/sc/w-<worker>``."""
    from pathlib import Path

    from . import worktree as worktree_mod

    root = worktree_mod.repo_root(repo) or Path(repo)
    return str(worktree_mod.checkout_path(root, worker_dir_name(worker),
                                          worktree_mod.PURPOSE_WORKER))


def _is_worker_checkout(path: str) -> bool:
    from pathlib import Path

    from . import worktree as worktree_mod

    return worktree_mod._read_record(Path(path)).get("purpose") == worktree_mod.PURPOSE_WORKER


def _claim_worker(path: str, worker: str, issue: str, session: str) -> dict:
    """Make the creation record of the checkout at ``path`` the fixed
    checkout of ``worker``: purpose ``worker``, ``worker``, ``scope``
    (``""`` between scopes), ``owner``."""
    from pathlib import Path

    from . import worktree as worktree_mod

    at = datetime.now().astimezone().isoformat(timespec="seconds")
    record = worktree_mod._read_record(Path(path)) or {"mode": "", "adopted": True}
    record.update({"purpose": worktree_mod.PURPOSE_WORKER, "worker": worker, "owner": session,
                   "scope": issue, "claimed_at": at})
    worktree_mod._write_record(Path(path), record)
    return {"session": session, "scope": issue, "at": at, "worker": worker,
            "purpose": worktree_mod.PURPOSE_WORKER}


#: ``scope-checkout`` exit codes for a fixed checkout it will not switch
#: (claunch-xneb1.1): changes not committed, or the previous scope's HEAD on
#: no remote ref and not in the integration branch.
EXIT_SCOPE_DIRTY = 6
EXIT_SCOPE_UNPUBLISHED = 7


class ScopeCheckoutRefused(MilestoneError):
    """A worker's fixed checkout that :func:`scope_checkout` leaves as it is:
    ``kind`` is ``dirty`` (``files``: the ``git status`` lines) or
    ``unpublished`` (``head``, ``branch``: commits nowhere else)."""

    def __init__(self, message: str, *, kind: str, worktree: str, files=None,
                 head: str = "", branch: str = "") -> None:
        super().__init__(message)
        self.kind, self.worktree = kind, worktree
        self.files, self.head, self.branch = list(files or []), head, branch

    @property
    def exit_code(self) -> int:
        return EXIT_SCOPE_DIRTY if self.kind == "dirty" else EXIT_SCOPE_UNPUBLISHED

    def to_json(self) -> dict:
        out: dict = {"kind": self.kind, "worktree": self.worktree}
        if self.kind == "dirty":
            out["files"] = self.files
        else:
            out.update({"head": self.head, "branch": self.branch})
        return out


def _made_with(path: str) -> set:
    """The ``??`` paths the checkout at ``path`` was made with (its creation
    snapshot, :func:`worktree.read_snapshot`): what a create hook brought on
    purpose, never a scope's leftover."""
    from pathlib import Path

    from . import worktree as worktree_mod

    entries = worktree_mod.read_snapshot(Path(path)).get("entries") or []
    return {str(e.get("path")) for e in entries if isinstance(e, dict) and e.get("path")}


#: Seconds after the creation snapshot (taken once the create hook and the
#: post steps are done) within which a link in the checkout counts as made
#: with it.
MADE_LINK_SLACK = 5


def _link_born(link) -> Optional[float]:
    """When the link itself was made, by ``os.lstat`` (never followed):
    its birth time where the platform keeps one, else its own mtime."""
    try:
        st = os.lstat(link)
    except OSError:
        return None
    born = getattr(st, "st_birthtime", None)
    return float(born) if born else float(st.st_mtime)


def _made_links(path: str, made: set, candidates=()) -> set:
    """The links (relative paths) the checkout at ``path`` was made with.
    The first link on the path of each ``??`` file of its creation snapshot
    (git lists the files inside a junction, never the junction); and, among
    the links on the paths of ``candidates``, those made no later than
    :data:`MADE_LINK_SLACK` seconds after the creation snapshot was taken
    (its ``taken_at``: after the hook and the post steps; the record's
    ``created_at`` is stamped before the hook runs, which can take minutes)
    -- a hook's junction whose target was empty at creation
    left nothing in the snapshot (s1433-bl review of a10ba5c27). What is
    below them is the create hook's or clone's, whatever appears there
    later."""
    from pathlib import Path

    from . import worktree as worktree_mod
    from .worktree_clone import links

    top = Path(path)
    out = set()
    for rel in made:
        link = links.link_on_path(top, rel)
        if link is not None:
            out.add(link.relative_to(top).as_posix())
    created = _when(worktree_mod.read_snapshot(top).get("taken_at"))
    if created is None:
        return out
    for rel in candidates:
        link = links.link_on_path(top, rel)
        if link is None:
            continue
        name = link.relative_to(top).as_posix()
        born = _link_born(link)
        if name not in out and born is not None and born <= created + MADE_LINK_SLACK:
            out.add(name)
    return out


def _below(rel: str, tops) -> bool:
    return any(rel == t or rel.startswith(t + "/") for t in tops)


def _declared_kept(path: str) -> List[str]:
    """The ``junctions``/``plain_copy`` paths the repository's clone block
    declares: what a clone brought, kept by the clean-up like a temp
    checkout's (:func:`worktree._clean_temp_untracked`)."""
    from pathlib import Path

    from . import worktree as worktree_mod

    root = worktree_mod.repo_root(path)
    cfg = worktree_mod.load_config(root) if root else None
    spec = getattr(cfg, "spec", None)
    out: List[str] = []
    for entry in (list(spec.junctions) + list(spec.plain_copy)) if spec is not None else []:
        if isinstance(entry, dict) and entry.get("path"):
            out.append(Path(str(entry["path"])).as_posix().strip("/"))
    return out


def _uncommitted(path: str) -> List[str]:
    """``git status`` lines (ignored files left out) of the checkout at
    ``path``, without the ``??`` files it was made with."""
    made = _made_with(path)
    out = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    lines: List[str] = []
    parts = out.split("\0")
    made_links = _made_links(path, made, [p[3:] for p in parts if p.startswith("?? ")])
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if not entry:
            continue
        if entry[:1] in ("R", "C"):
            i += 1  # the rename's source path follows
        if entry.startswith("?? ") and (entry[3:] in made or _below(entry[3:], made_links)):
            continue
        lines.append(entry)
    return lines


def _head_kept(path: str, sha: str, integration_branch: str, remote: str) -> Tuple[bool, str, str]:
    """``(kept, head, branch)``: whether the HEAD of the checkout at ``path``
    is somewhere else than this checkout -- in ``sha`` (the start of the next
    scope), in the integration branch (local or ``<remote>/<branch>``), or in
    any remote-tracking ref. Read from the refs this clone has; no fetch."""
    head = _git(path, "rev-parse", "HEAD").stdout.strip()
    branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
    if _git(path, "merge-base", "--is-ancestor", head, sha, check=False).returncode == 0:
        return True, head, branch
    for ref in (f"refs/heads/{integration_branch}" if integration_branch else "",
                f"refs/remotes/{remote}/{integration_branch}"
                if remote and integration_branch else ""):
        if ref and _git(path, "rev-parse", "--verify", "--quiet", ref,
                        check=False).returncode == 0 and \
                _git(path, "merge-base", "--is-ancestor", head, ref,
                     check=False).returncode == 0:
            return True, head, branch
    held = _git(path, "for-each-ref", "--contains", head, "--format=%(refname)",
                "refs/remotes/", check=False).stdout.split()
    return bool(held), head, branch


def _clean_untracked(path: str) -> dict:
    """``git clean -fd`` without ``-x``, done by claunch's own deletion: the
    untracked files ``git ls-files --others --exclude-standard`` lists go
    through :func:`worktree_remove.delete_entries` -- a link removed as
    itself and never followed, nothing below a link touched -- so ignored
    files (build output) stay. The ``??`` files the checkout was made with,
    the links it was made with (link and target both) and the clone block's
    declared paths stay too. ``git clean`` itself is
    not run: what it does with a junction on Windows is not something this
    code can promise."""
    from . import worktree_remove

    made = _made_with(path)
    declared = _declared_kept(path)
    rels = [r for r in _git(path, "ls-files", "--others", "--exclude-standard", "-z")
            .stdout.split("\0") if r]
    made_links = _made_links(path, made, rels)
    rels = [r for r in rels if r not in made and not _below(r, declared)
            and not _below(r, made_links)]
    # git walks into a junction and lists what is inside it: name the link
    # itself instead, which delete_entries removes as itself (the files
    # below it, in its target, are never touched).
    from pathlib import Path

    from .worktree_clone import links

    top = Path(path)
    named: List[str] = []
    for r in rels:
        link = links.link_on_path(top, r)
        rel = link.relative_to(top).as_posix() if link is not None else r
        if rel not in named:
            named.append(rel)
    rels = named
    if not rels:
        return {"removed": [], "skipped": [], "left": []}
    done = worktree_remove.delete_entries(path, rels)
    return {"removed": done["removed"], "skipped": done["skipped"], "left": done["left"]}


def _move_checkout(repo: str, src: str, dest: str) -> str:
    """``git worktree move src dest``; answers ``""`` or git's error. Nothing
    is deleted when it fails (a held file on Windows): the checkout stays
    where it was."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    done = _git(repo, "worktree", "move", src, dest, check=False)
    return "" if done.returncode == 0 else (done.stderr or done.stdout).strip() or \
        f"git worktree move exited {done.returncode}"


def _worktrees(repo: str) -> List[Tuple[str, str]]:
    """``(path, branch)`` of each worktree git lists for ``repo``, the main
    checkout first; the branch is ``""`` when detached."""
    out: List[Tuple[str, str]] = []
    path, branch = "", ""
    for line in _git(repo, "worktree", "list", "--porcelain").stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            path, branch = line[len("worktree "):], ""
        elif line.startswith("branch "):
            branch = line[len("branch "):].removeprefix("refs/heads/")
        elif not line and path:
            out.append((os.path.abspath(path), branch))
            path = ""
    return out


def _scope_worktrees(repo: str) -> List[Tuple[str, str, str]]:
    """``(path, branch, scope id)`` of each scope checkout of ``repo``, by
    what git registered and not by where it is (claunch-t9ska.3): a
    worktree on ``scope/<id>``, or one whose directory is ``scope-<id>`` (a
    checkout left detached or on another branch). A checkout someone moved
    by hand is found at its registered path; a link that points at it from
    elsewhere is never the way in (th-a0dbf0 m-79c2ad96)."""
    out: List[Tuple[str, str, str]] = []
    for path, branch in _worktrees(repo)[1:]:
        if branch.startswith("scope/"):
            out.append((path, branch, branch[len("scope/"):]))
        elif os.path.basename(os.path.normpath(path)).startswith("scope-"):
            out.append((path, branch, os.path.basename(os.path.normpath(path))[len("scope-"):]))
    return out


def _scratch_alias(scratch: str, issue: str) -> Tuple[str, str]:
    """``(path, kind)`` of ``<scratch>/scope-<issue>``, where scope checkouts
    were made before claunch-t9ska.3, judged by ``os.lstat`` alone
    (:func:`links.classify`): never followed."""
    from .worktree_clone import links

    if not scratch:
        return "", links.MISSING
    alias = os.path.join(os.path.abspath(scratch), scope_dir_name(issue))
    return alias, links.classify(alias)


def scope_checkout(repo: str, issue: str, sha: str, *, scratch: str = "",
                   session: str = "", worker: str = "", integration_branch: str = "",
                   remote: str = "") -> dict:
    """The worker's checkout of scope ``issue``: branch ``scope/<issue>`` at
    ``sha`` in a worktree of ``repo`` (claunch-l3pur.1).

    An existing checkout of the scope is reused wherever git has it
    registered (:func:`_scope_worktrees`: on ``scope/<issue>``, or named
    ``scope-<issue>``) -- one made in the scratch before claunch-t9ska.3, or
    moved by hand -- with ``git switch -C scope/<issue> <sha>`` there.
    Otherwise it is made through :func:`worktree.create` (purpose ``scope``,
    the create hook or clone block when the repository has one) at
    ``<worktrees_dir>/sc/scope-<issue>``: the repository's volume, where a
    block clone works (claunch-f0rjn), moved only by ``CLAUNCH_WORKTREE_DIR``
    (I15). ``scratch`` no longer places it; ``<scratch>/scope-<issue>`` is
    only looked at, as a link at most, and never followed.

    The creation record names ``session`` and the scope: :func:`scope_prune`
    reads it, and a session removes only its own checkouts.

    With ``worker`` the checkout is that worker's fixed one,
    ``<worktrees_dir>/sc/w-<worker>`` (claunch-xneb1.1, th-fb4789
    m-a8e7f311), reused for every scope: :func:`_worker_checkout`."""
    if not issue:
        raise MilestoneError("scope-checkout: a scope id is required")
    repo = os.path.abspath(repo)
    sha = _full(repo, sha, "scope-checkout")
    branch = f"scope/{issue}"
    name = scope_dir_name(issue)
    if worker:
        return _worker_checkout(repo, issue, sha, worker=worker, session=session,
                                integration_branch=integration_branch, remote=remote)
    from .worktree_clone import links

    alias, kind = _scratch_alias(scratch, issue)
    notes: List[str] = []
    if kind in (links.DIR_LINK, links.FILE_LINK):
        notes.append(f"{alias} is a link; not followed -- the checkout is used at the "
                     "path git registered")
    # A worker's fixed checkout is never taken over here: it is that worker's.
    scoped = [(p, b, i) for p, b, i in _scope_worktrees(repo) if not _is_worker_checkout(p)]
    found = [p for p, b, i in scoped if b == branch] or \
        [p for p, b, i in scoped if os.path.basename(os.path.normpath(p)) == name]
    if found:
        path = found[0]
        if not os.path.isdir(path):
            raise MilestoneError(f"{path}: registered for {branch} but the directory "
                                 "is missing (git worktree prune, then retry)")
        _git(path, "switch", "-C", branch, sha)
        owner = _claim_scope(path, issue, session)
        return {"worktree": path, "branch": branch, "head": sha, "created": False,
                "owner": owner, **({"notes": notes} if notes else {})}
    exists = _git(repo, "rev-parse", "--verify", "--quiet",
                  f"refs/heads/{branch}", check=False).returncode == 0
    if exists:
        # A branch left by an earlier checkout of this scope: it starts over at
        # the integration tip, as ``worktree add -B`` did.
        _git(repo, "branch", "-f", branch, sha)
    path = _checkout(repo, "", branch, purpose="scope", name=name, scope=issue,
                     start="" if exists else sha, owner=session or None)
    owner = _scope_owner(path) or {"session": session, "scope": issue, "at": ""}
    head = _git(path, "rev-parse", "HEAD").stdout.strip()
    return {"worktree": path, "branch": branch, "head": head, "created": True,
            "owner": owner, **({"notes": notes} if notes else {})}


def _worker_checkout(repo: str, issue: str, sha: str, *, worker: str, session: str,
                     integration_branch: str, remote: str) -> dict:
    """The fixed checkout of ``worker`` on ``scope/<issue>`` at ``sha``
    (claunch-xneb1.1).

    Missing: this session's checkout of the same scope (``sc/scope-<issue>``,
    made before the fixed one) is moved there with ``git worktree move`` --
    its work and build output come along -- else it is made as any scope
    checkout is (:func:`_checkout`, purpose ``scope``: the create hook and
    the scope post steps), and recorded as purpose ``worker``.

    There (or just moved there), before anything changes:
    :class:`ScopeCheckoutRefused` ``dirty`` when ``git status`` (ignored
    files left out, the ``??`` files it was made with too) is not empty;
    ``unpublished`` when its HEAD is in none of ``sha``, the integration
    branch, a remote-tracking ref (:func:`_head_kept`). Then ``git switch -C
    scope/<issue> <sha>`` and the clean-up of untracked files
    (:func:`_clean_untracked`: ``clean -fd``, no ``-x``, links never
    followed) -- the build output, ignored, stays for an incremental build."""
    from . import worktree as worktree_mod

    branch = f"scope/{issue}"
    path = worker_checkout_path(repo, worker)
    registered = {os.path.normcase(p): b for p, b in _worktrees(repo)[1:]}
    created = False
    moved_from = ""
    if os.path.exists(path) and os.path.normcase(os.path.abspath(path)) not in registered:
        raise MilestoneError(f"{path} exists and is not a worktree of {repo}")
    if not os.path.exists(path):
        legacy = [p for p, b, i in _scope_worktrees(repo)
                  if not _is_worker_checkout(p) and (b == branch or i == issue)
                  and (_scope_owner(p) or {}).get("session") == session and session]
        if legacy:
            err = _move_checkout(repo, legacy[0], path)
            if err:
                raise MilestoneError(f"scope-checkout: could not move {legacy[0]} to {path} "
                                     f"({err}); it stays where it is, nothing was deleted")
            moved_from = legacy[0]
        else:
            exists = _git(repo, "rev-parse", "--verify", "--quiet",
                          f"refs/heads/{branch}", check=False).returncode == 0
            if exists:
                _git(repo, "branch", "-f", branch, sha)
            path = _checkout(repo, "", branch, purpose=worktree_mod.PURPOSE_SCOPE,
                             name=worker_dir_name(worker), scope=issue,
                             start="" if exists else sha, owner=session or None)
            created = True
    cleaned: dict = {"removed": [], "skipped": [], "left": []}
    if not created:
        dirty = _uncommitted(path)
        if dirty:
            raise ScopeCheckoutRefused(
                f"{path}: {len(dirty)} uncommitted change(s) (first: {dirty[0]}); "
                "commit or remove them, then run scope-checkout again",
                kind="dirty", worktree=path, files=dirty)
        kept, head, at = _head_kept(path, sha, integration_branch, remote)
        if not kept:
            raise ScopeCheckoutRefused(
                f"{path}: HEAD {head[:12]} ({at or 'detached'}) is on no remote ref and not "
                f"in {integration_branch or 'the integration branch'}; publish it first",
                kind="unpublished", worktree=path, head=head, branch=at)
        _git(path, "switch", "-C", branch, sha)
        cleaned = _clean_untracked(path)
    owner = _claim_worker(path, worker, issue, session)
    head = _git(path, "rev-parse", "HEAD").stdout.strip()
    return {"worktree": path, "branch": branch, "head": head, "created": created,
            "owner": owner, "worker": worker,
            "cleaned": len(cleaned["removed"]),
            **({"clean_left": cleaned["left"]} if cleaned["left"] else {}),
            **({"moved_from": moved_from} if moved_from else {})}


def scope_prune(repo: str, board, *, integration_branch: str, remote: str = "",
                session: str = "", dry_run: bool = False, scratch: str = "",
                worker: str = "") -> dict:
    """Remove this session's finished scope checkouts of ``repo``
    (claunch-l3pur.1): ``{"removed": [...], "kept": [{worktree, scope,
    reason}], "partial": [{worktree, scope, reason, left}], "unlinked":
    [...]}``. ``partial`` is a checkout whose files could not all be removed
    (a held file, a path the walk could not delete): it stays registered with
    what is left, and the next prune tries it again.

    A scope checkout (:func:`_scope_worktrees`, by what git registered,
    wherever it is) goes only when all of these hold: its owner record
    (the creation record, or the legacy :data:`SCOPE_OWNER`) names
    ``session``; the record's scope is the one its branch names; it is on
    ``scope/<id>``; scope ``<id>`` is closed on the board; its HEAD is in
    ``integration_branch`` (local, or ``<remote>/<branch>``). Then it goes
    through the one removal, :func:`worktree_remove.remove`
    (claunch-t9ska.4): a link inside is removed as itself and never followed,
    a checkout with modified tracked files or ``??`` files it was not made
    with stays with the reason, a held file is retried once. Anything that
    cannot be told keeps the checkout.

    A removed scope's ``<scratch>/scope-<id>`` that is a link (a checkout
    moved by hand and linked back, th-a0dbf0 m-79c2ad96) is removed as a link
    (:func:`links.remove_link`), never followed: ``unlinked``.

    A worker's fixed checkout (purpose ``worker``, claunch-xneb1.1) is never
    removed: when it is this session's and its scope is done (closed, HEAD
    in the integration branch) the record's scope is emptied. Each one is
    listed in ``fixed`` (``{worktree, worker, scope, state}``, ``state``
    ``released`` or ``kept: <why>``) and costs no exit code. With ``worker``
    and no ``sc/w-<worker>`` yet, the latest of this session's scope
    checkouts that would be removed (by its record's claim or creation
    time) is moved there instead (``git worktree move``) and recorded as
    the fixed checkout, scope empty: ``adopted``. When the move fails,
    nothing is removed in this call -- every one stays, in ``kept``, with
    git's reason (a held file on Windows); there is no fallback to delete."""
    from . import worktree_remove
    from .worktree_clone import links

    repo = os.path.abspath(repo)
    _git(repo, "worktree", "prune", check=False)
    tips = [ref for ref in (f"refs/heads/{integration_branch}",
                            f"refs/remotes/{remote}/{integration_branch}" if remote else "")
            if ref and _git(repo, "rev-parse", "--verify", "--quiet", ref,
                            check=False).returncode == 0]
    removed: List[str] = []
    kept: List[dict] = []
    partial: List[dict] = []
    unlinked: List[str] = []
    fixed: List[dict] = []
    adopted: List[dict] = []
    done_scopes: List[Tuple[str, str, str]] = []  # (path, scope, claimed/created at)

    def finished(issue: str, path: str) -> str:
        """``""`` when scope ``issue`` is closed and the HEAD at ``path`` is
        in the integration branch, else why not."""
        try:
            status = str(board.show(issue).get("status") or "")
        except Exception as exc:  # noqa: BLE001 -- unreadable: keep it
            return f"cannot read scope {issue}: {exc}"
        if status != "closed":
            return f"scope {issue} is {status or 'unknown'}"
        head = _git(path, "rev-parse", "HEAD").stdout.strip()
        if not any(_git(repo, "merge-base", "--is-ancestor", head, tip,
                        check=False).returncode == 0 for tip in tips):
            return (f"HEAD {head[:12]} is not in {integration_branch}"
                    + ("" if tips else " (the branch is not here)"))
        return ""

    for path, branch, issue in _scope_worktrees(repo):

        def keep(reason: str) -> None:
            kept.append({"worktree": path, "scope": issue, "reason": reason})

        if not os.path.isdir(path):
            keep("the directory is missing")
            continue
        owner = _scope_owner(path)
        if owner is None:
            keep("no owner record (claunch-create.json or " + SCOPE_OWNER + ")")
            continue
        if owner.get("purpose") == "worker":
            row = {"worktree": path, "worker": owner.get("worker") or "",
                   "scope": owner.get("scope") or ""}
            if not session or owner.get("session") != session:
                row["state"] = f"kept: owned by {owner.get('session') or '?'}"
            elif not row["scope"]:
                row["state"] = "kept: no scope"
            else:
                why = finished(row["scope"], path)
                if why:
                    row["state"] = "kept: " + why
                else:
                    row["state"] = "released"
                    if not dry_run:
                        _claim_worker(path, row["worker"], "", session)
            fixed.append(row)
            continue
        if not session or owner.get("session") != session:
            keep(f"owned by {owner.get('session') or '?'}, not {session or '?'}")
            continue
        issue = str(owner.get("scope") or issue)
        if branch != f"scope/{issue}":
            keep(f"on {branch or 'a detached HEAD'}, not scope/{issue}")
            continue
        why = finished(issue, path)
        if why:
            keep(why)
            continue
        done_scopes.append((path, issue, str(owner.get("at") or "")))

    target = worker_checkout_path(repo, worker) if worker else ""
    if target and done_scopes and not os.path.exists(target):
        path, issue, _ = max(done_scopes, key=lambda d: (_when(d[2]) or 0.0, d[0]))
        err = "" if dry_run else _move_checkout(repo, path, target)
        if err:
            for p, i, _ in done_scopes:
                kept.append({"worktree": p, "scope": i,
                             "reason": f"adopting {path} as {target} failed ({err}); "
                                       "nothing removed"})
            done_scopes = []
        else:
            if not dry_run:
                _claim_worker(target, worker, "", session)
            adopted.append({"worktree": target, "moved_from": path, "scope": issue,
                            "worker": worker})
            done_scopes = [d for d in done_scopes if d[0] != path]

    for path, issue, _ in done_scopes:

        def keep(reason: str) -> None:
            kept.append({"worktree": path, "scope": issue, "reason": reason})

        done = worktree_remove.remove(repo, path, session=session, dry_run=dry_run)
        if done["state"] == worktree_remove.PARTIAL:
            partial.append({"worktree": path, "scope": issue, "left": done["left"],
                            "reason": done["reason"]})
            continue
        if done["state"] != worktree_remove.REMOVED:
            keep(done["reason"])
            continue
        removed.append(path)
        alias, kind = _scratch_alias(scratch, issue)
        if kind == links.DIR_LINK and not dry_run:
            try:
                links.remove_link(alias)
                unlinked.append(alias)
            except OSError as exc:
                keep(f"{alias}: the link stays ({exc})")
    return {"removed": removed, "kept": kept, "partial": partial, "unlinked": unlinked,
            "fixed": fixed, "adopted": adopted, "dry_run": dry_run}



# --------------------------------------------------------------------------- #
# commits across hosts (claunch-u5ql1): push by the worker, fetch by the
# scheduler, both by full SHA (docs/remote-commit-protocol.md)
# --------------------------------------------------------------------------- #

#: Branch names a worker's publish never writes, whatever the epic says.
NEVER_PUBLISH = ("master", "main")


def _branch_name(ref: str, what: str) -> str:
    name = commit_ref.normalize_ref(str(ref or ""))
    if not name:
        raise MilestoneError(f"{what}: {ref!r} is not a branch name (no HEAD, ~, @{{}}, "
                             "refs/remotes/...)")
    return name


def _full(cwd: str, sha: str, what: str) -> str:
    got = _git(cwd, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}",
               check=False).stdout.strip()
    if not got:
        raise MilestoneError(f"{what}: {sha!r} is not a commit in {cwd}")
    return got


def publish(planner: dict, workdir: str, branch: str, *, sha: str = "",
            remote: str = "", integration: bool = False, board=None) -> dict:
    """Push one commit to ``remote``'s ``refs/heads/<branch>`` and confirm the
    remote holds it there (:func:`commit_ref.check_pushed`) -- the sending side
    of a result crossing hosts. ``sha`` defaults to ``workdir``'s HEAD.

    A scope branch is the one worker's: the push replaces its tip (``+``),
    because a scope run after a failed candidate starts again from the
    integration tip. What the scheduler merges is the full SHA it fetches,
    never the name, so a replaced tip cannot slip a different commit in.

    Refused before anything is pushed: ``master``/``main``, the planner's
    ``base_branch``, and its ``integration_branch`` unless ``integration`` --
    the scheduler's own publish of the integration branch, which is
    fast-forward only. Answers ``{remote, branch, sha, ref, line, lfs}``;
    ``ref`` is the ``<sha> @ <remote>/<branch>`` pair the report carries.

    LFS (claunch-r1mxf): the push runs with ``--no-verify``, so git-lfs's
    pre-push hook never uploads anything. Before the ref is pushed,
    :func:`lfs_push.ensure_objects` uploads the LFS objects of the files that
    differ between the commit and its merge-base with ``<remote>/<branch>``
    (else ``<remote>/<base_branch>``, else the whole tree); a failure there
    pushes no ref. ``lfs`` carries ``{lfs, base, oids}`` -- the base used and
    how many oids were named. An object present only in a commit between the
    base and the tip (changed again before the tip) is not uploaded."""
    remote = (remote or _remote(planner)).strip()
    if not remote or remote.startswith("-"):
        raise MilestoneError(f"publish: {remote!r} is not a remote name")
    name = _branch_name(branch, "publish")
    base = str(planner.get("base_branch") or "")
    integ = str(planner.get("integration_branch") or "")
    if name in NEVER_PUBLISH or (base and name == base):
        raise MilestoneError(f"publish: {name} is the base branch -- a worker never "
                             "pushes it (master is reached only by 'claunch milestone land')")
    if integration:
        if name != integ:
            raise MilestoneError(f"publish --integration: {name} is not the planner's "
                                 f"integration_branch ({integ or 'none recorded'})")
    elif integ and name == integ:
        raise MilestoneError(f"publish: {name} is the integration branch -- only the "
                             "scheduler publishes it (--integration)")
    full = _full(workdir, sha or "HEAD", "publish")
    spec = f"{full}:refs/heads/{name}" if integration else f"+{full}:refs/heads/{name}"
    try:
        lfs = lfs_push.ensure_objects(
            workdir, remote, full,
            base_refs=(f"refs/remotes/{remote}/{name}",
                       *((f"refs/remotes/{remote}/{base}",) if base else ())))
    except lfs_push.LfsPushError as exc:
        raise MilestoneError(f"publish {name}: {exc}") from None
    push = _git(workdir, "push", "--no-verify", remote, spec, check=False)
    if push.returncode != 0:
        raise MilestoneError(f"git push {remote} {spec}: "
                             f"{_tail(push.stderr or push.stdout, 5)}")
    code, lines = commit_ref.check_pushed(workdir, remote, name, full)
    if code != commit_ref.CONFIRMED:
        raise MilestoneError("; ".join(lines))
    out = {"remote": remote, "branch": name, "sha": full,
           "ref": f"{full} @ {remote}/{name}", "line": lines[0], "lfs": lfs}
    # claunch-0d6c2: a worker's scope push marks the scope as waiting for
    # integrate (scope/<id> branches only; never the integration publish).
    # The push is already confirmed: a failed label write is a warning, not
    # a failed publish.
    if board is not None and not integration and name.startswith("scope/"):
        issue = name[len("scope/"):]
        try:
            mark_awaiting_integrate(board, issue)
            out["awaiting_integrate"] = issue
        except Exception as exc:  # noqa: BLE001
            out["warning"] = (f"{LABEL_AWAITING_INTEGRATE} label not added on "
                              f"{issue}: {exc}")
    return out


def fetch_result(worktree: str, remote: str, ref: str, sha: str, *,
                 protected=()) -> str:
    """The receiving side: fetch ``<remote>/<ref>`` into ``worktree``'s clone
    and require its tip to be exactly ``sha`` (a full SHA). Answers the
    protocol's ``OK ...`` line; raises :class:`MilestoneError` with its
    ``NOT FOUND ...`` line, nothing guessed. ``protected`` names branches a
    worker result never arrives on (the integration branch itself)."""
    name = _branch_name(ref, "--worker-ref")
    if name in protected or name in NEVER_PUBLISH:
        raise MilestoneError(f"--worker-ref {name}: a worker result arrives on its scope "
                             "branch, not on this one")
    if not commit_ref.FULL_SHA.match(str(sha or "")):
        raise MilestoneError(f"--worker-sha must be the full 40-hex SHA the worker pushed "
                             f"(got {sha!r}); a short one is not a cross-host reference")
    code, lines = commit_ref.check_received(worktree, remote, name, sha, "exact", None)
    if code != commit_ref.CONFIRMED:
        raise MilestoneError(" -- ".join(lines))
    return lines[0]


def _run_test(cmd: str, cwd: str, timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              check=False)
    except subprocess.TimeoutExpired as exc:
        # TimeoutExpired carries the partial output as bytes even under
        # text=True (CPython does not decode it), so a command that printed
        # before the deadline would otherwise break ``stdout + "\n"``.
        def text(v):
            if isinstance(v, bytes):
                return v.decode("utf-8", errors="replace")
            return v or ""
        err = text(exc.stderr)
        return subprocess.CompletedProcess(
            cmd, 124, text(exc.stdout),
            (err + "\n" if err else "") + f"timed out after {timeout}s")


NO_CANDIDATE_TEST = (
    "no candidate test: {epic}'s planner records no candidate_test and the candidate's "
    ".claunch/pool.yaml has no `test` block; declare the repository's test there "
    "(test: steps: - linux: ... windows: ... default: ...), or set a one-off command "
    "with 'claunch milestone planner --spec <spec> --set candidate_test=<command> --by <you>'")


def _run_candidate_tests(test_cmd: str, checkout: str, timeout: int):
    """Run the candidate's test. ``test_cmd`` is the epic's ``candidate_test``
    and wins; empty, the checkout's ``.claunch/pool.yaml`` ``test`` block is
    run for this machine's platform (claunch-nb3vu), step by step, stopping at
    the first failure. Answers None when everything passed, else
    ``(command, CompletedProcess)`` of the failing one. A block with no
    command for this platform (every step skipped) raises: a candidate nothing
    was run on must not merge."""
    if test_cmd:
        run = _run_test(test_cmd, checkout, timeout)
        return None if run.returncode == 0 else (test_cmd, run)
    from pathlib import Path

    from . import tree_setup

    os_name = tree_setup.os_name()
    try:
        plan = pool_setup.read_test(Path(checkout), os_name, float(timeout))
    except pool_setup.SetupError as exc:
        raise MilestoneError(f"candidate test cannot be read: {exc}") from None
    if plan is None:
        raise MilestoneError(NO_CANDIDATE_TEST.format(epic="the epic"))
    steps = [st for st in plan.steps if st.argv is not None]
    if not steps:
        raise MilestoneError(
            f"no candidate test on {os_name}: every step of the candidate's "
            f"{pool_setup.FILE} `test` names no command for {os_name} and no default; "
            "nothing was run, so the candidate is not merged")
    for st in steps:
        run = _run_test(st.text, checkout, int(st.timeout))
        if run.returncode != 0:
            return st.text, run
    return None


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


def direct_outside(board, scope: str, repo: str, head: str, result: str) -> List[str]:
    """The files the result changes (``head...result``: from the merge-base
    of the integration branch's tip ``head`` and ``result``) that ``scope``'s
    allowlist (:func:`allowlist_of`) does not cover. Used for a direct scope,
    whose allowlist is the files its request named. :func:`integrate` warns
    about them and stops only for :func:`_outside_stops` (claunch-5yo74).

    The diff starts at the tip, not at the scope's base: a worker that merged
    the integration branch carries the other scopes' results landed since its
    base, and ``base...result`` counted those as its own (claunch-a3isj). A
    worker that did not merge it has the base as that merge-base, as before."""
    allow = allowlist_of(board, scope)
    names = _git(repo, "diff", "--name-only", f"{head}...{result}").stdout.split("\n")
    return [p for p in (_path(n) for n in names) if p
            and not any(_covers(p, e) for e in allow)]


def _outside_stops(board, name: str, scope: str, files: List[str]) -> List[dict]:
    """The ``files`` a scope may not edit although they lie outside its
    allowlist (claunch-5yo74): a path matching the planner's ``excluded_globs``
    or an unshared path another live scope's allowlist covers. Each entry has
    ``path``, ``why`` and the glob or the other scope. Everything else outside
    the allowlist is a warning."""
    epic = find_epic(board, name)
    globs, _ = _excluded_globs(board, epic["id"])
    stops = [{"path": p, "glob": g, "why": f"matches excluded glob {g}"}
             for p in files for g in globs if _matches(p, g)]
    stopped = {s["path"] for s in stops}
    shared_set = _planner_globs(planner_of(board, epic["id"]).get("shared_globs"))
    own = [p for p in files if p not in stopped and not _shared(p, shared_set)]
    overlaps, _ = _others_holding(board, name, epic["id"], scope, own)
    stops += [{"path": o["path"], "scope": o["scope"],
               "why": f"in {o['scope']}'s allowlist ({o['assignee']})"} for o in overlaps]
    return stops


def _base_control(worktree: str, head: str, test_cmd: str, timeout: int) -> dict:
    """Run the candidate test the same way on ``head`` alone -- the
    integration branch without the scope (claunch-7rmck). ``{result:
    passed|failed|unknown, command, exit, tail, why}``: ``unknown`` when it
    could not be run (no test for this platform on ``head``, a worktree that
    would not check out) -- the candidate's failure is then counted as before."""
    tmp, ck = _temp_path(worktree, "b")
    started = time.monotonic()
    try:
        try:
            _temp_checkout(worktree, tmp, head)
        except MilestoneError as exc:
            return {"result": "unknown", "why": _tail(str(exc), 3), "checkout": ck}
        try:
            failed = _run_candidate_tests(test_cmd, tmp, timeout)
        except MilestoneError as exc:
            return {"result": "unknown", "why": str(exc), "checkout": ck}
        seconds = round(time.monotonic() - started, 1)
        if failed is None:
            return {"result": "passed", "seconds": seconds, "checkout": ck}
        command, run = failed
        return {"result": "failed", "command": command, "exit": run.returncode,
                "seconds": seconds, "tail": _tail(run.stdout + "\n" + run.stderr),
                "checkout": ck}
    finally:
        _drop_checkout(worktree, tmp)


_BASE_MARK = re.compile(r"^" + re.escape(INTEGRATION_BASE_FAILED)
                        + r" @ ([0-9a-f]{7,40}): `(.*?)` exit (-?\d+)")


def _base_known_failed(board, name: str, head: str) -> Optional[dict]:
    """The base result the epic already records for ``head`` (an
    ``INTEGRATION BASE FAILED @ <head>`` comment), so the next candidate on
    the same HEAD does not run the comparison again (claunch-7rmck). None
    when the epic records none for this HEAD: a moved HEAD is measured anew."""
    epic = find_epic(board, name)["id"]
    for t in reversed(_comments(board, epic)):
        m = _BASE_MARK.match(t)
        if m and head.startswith(m.group(1)):
            return {"result": "failed", "command": m.group(2), "exit": int(m.group(3)),
                    "seconds": 0.0, "cached": True}
    return None


def _base_line(base: dict) -> str:
    if base["result"] == "failed":
        return f"`{base.get('command')}` exit {base.get('exit')}"
    if base["result"] == "unknown":
        return f"대조 불가 — {base.get('why') or '?'}"
    return "pass"


def _record_base_failure(board, name: str, scope: str, head: str, candidate: str,
                         command: str, test, base: dict) -> dict:
    """The candidate and the integration branch's HEAD alone both fail the
    test: write it on the scope, uncounted, and once per HEAD on the epic, for
    the scheduler to ask the user (claunch-7rmck)."""
    board.comment(scope, f"{CANDIDATE_BASE_FAILED}: @ {head[:12]} = {candidate[:12]}: "
                         f"`{command}` exit {test.returncode}; base {head[:12]} alone: "
                         f"{_base_line(base)} — 환경 또는 통합 브랜치 원인, 범위 실패로 "
                         "세지 않는다\n" + _tail(test.stdout + "\n" + test.stderr, 10))
    epic = find_epic(board, name)["id"]
    mark = f"{INTEGRATION_BASE_FAILED} @ {head[:12]}"
    noted = any(t.startswith(mark) for t in _comments(board, epic))
    if not noted:
        board.comment(epic, f"{mark}: `{base.get('command')}` exit {base.get('exit')} "
                            f"(첫 확인: {scope} 후보) — 통합 브랜치 끝에서도 시험이 "
                            "실패한다. 저장소 환경이나 통합 브랜치를 고치기 전에는 어느 "
                            "범위든 test 단계에서 실패한다\n" + _tail(base.get("tail") or "", 10))
    return {"epic": epic, "epic_noted": not noted, **failures(board, scope)}


def open_subissues(shown: dict) -> List[dict]:
    """The scope's sub-issues still open, from its ``show`` row: the
    parent-child dependents not closed, ``{id, status, title}`` each
    (claunch-po8mi). Read off the row the caller already holds -- no board
    call of its own."""
    out = []
    for d in shown.get("dependents") or []:
        if d.get("dependency_type") != "parent-child":
            continue
        status = str(d.get("status") or "")
        if status == "closed":
            continue
        out.append({"id": str(d.get("id") or ""), "status": status,
                    "title": str(d.get("title") or "")})
    return out


def _claimed_by(row: dict) -> str:
    """The holder of a live claim on ``row`` (status ``in_progress`` with an
    assignee), or ``""``. The scheduler never claims a scope: any holder is
    another actor, whose claim bd keeps the scheduler from reassigning
    (claunch-5vnz8)."""
    if str(row.get("status") or "") != "in_progress":
        return ""
    return str(row.get("assignee") or "")


def _close_unassigned(board, issue: str, reason: str, *, assignee: str = "") -> None:
    """Close ``issue`` as the scheduler: ``bd close`` refuses an actor that is
    not the assignee (claunch-bcbtp; ``--force`` is ruled out by decision 8),
    so the assignee is cleared first. The caller records who it was."""
    if assignee:
        board.update(issue, "--assignee", "")
    board.close(issue, reason)


def _restore_assignee(board, issue: str, assignee: str) -> bool:
    """Put ``assignee`` back after a refused close; best effort."""
    if not assignee:
        return True
    try:
        board.update(issue, "--assignee", assignee)
        return True
    except Exception:  # noqa: BLE001
        return False


#: Whether a failed deferred build holds the integration branch's merges when
#: the epic's planner says nothing (``hold_merges``). The user has not decided
#: the default yet (th-16de28 m-4f51866c): this line is the one to flip.
HOLD_MERGES_DEFAULT = True
#: A deferred build's timeout: the engine build's (:func:`build`).
DEFERRED_BUILD_TIMEOUT = 4 * 3600
DEFERRED_CLEARED = "DEFERRED CLEARED"


def deferred_config(board, name: str, epic_shown: Optional[dict] = None) -> dict:
    """The epic's deferred build (claunch-8nhve): ``{on, command, hold,
    checkout}``. ``on`` needs the planner's ``deferred_build`` true; the
    command is the epic's ``build_command`` -- the one the milestone-end
    :func:`build` runs, so the two never differ. ``hold`` is ``hold_merges``,
    :data:`HOLD_MERGES_DEFAULT` when unset. An epic with no planner block has
    no deferred build. ``epic_shown`` is a ``show`` of the epic already read
    (:func:`_scope`): a merge pays no extra board call for it."""
    try:
        if epic_shown and epic_shown.get("id"):
            planner = _planner_from(board, epic_shown["id"], epic_shown)
        else:
            planner = planner_of(board, find_epic(board, name)["id"])
    except MilestoneError:
        return {"on": False, "command": "", "hold": False, "checkout": ""}
    hold = _flag_value(planner.get("hold_merges"))
    return {"on": _flag_value(planner.get("deferred_build")) is True,
            "command": str(planner.get("build_command") or "").strip(),
            "hold": HOLD_MERGES_DEFAULT if hold is None else hold,
            "checkout": str(planner.get("deferred_build_checkout") or "").strip()}


def _deferred_queue(queue=None):
    if queue is not None:
        return queue
    from .delayed_sweep import Queue
    return Queue()


def deferred_hold(cfg: dict, worktree: str, head: str, fixes=(), queue=None) -> Optional[dict]:
    """The ``held`` answer of an integrate that a failed deferred build stops,
    or None. Only an epic with the deferred build on and ``hold`` true holds.
    A ``--fixes`` id must be one of this repository's deferred build jobs
    (a typo is refused); one naming an unresolved failure lets the merge
    through."""
    fixes = [f for f in (fixes or ()) if str(f).strip()]
    if not (cfg.get("on") and cfg.get("hold")) and not fixes:
        return None
    q = _deferred_queue(queue)
    if fixes:
        known = {j["id"] for j in q.command_jobs(worktree)}
        unknown = [f for f in fixes if f not in known]
        if unknown:
            raise MilestoneError(f"--fixes {', '.join(unknown)}: no deferred build job of "
                                 "this repository has that id (claunch delayed-sweep status "
                                 "--repo <worktree> lists them)")
    if not (cfg.get("on") and cfg.get("hold")):
        return None
    unresolved = q.unresolved_failures(worktree, head)
    if not unresolved or set(fixes) & {j["id"] for j in unresolved}:
        return None
    first = unresolved[0]
    jobs = [{"job": j["id"], "sha": j["sha"], "command": j["command"],
             "log": j["receipt"] or "", "issue": j["issue"]} for j in unresolved]
    return {"result": "held", "stage": "deferred-failed", "uncounted": True,
            "deferred_failed": jobs,
            "why": (f"deferred build {first['id']} failed @ {first['sha'][:12]} "
                    f"(`{first['command']}`, log {first['receipt'] or '-'})"
                    + (f" and {len(unresolved) - 1} more" if len(unresolved) > 1 else "")
                    + ": hold_merges holds new merges on this branch -- merge a fix with "
                    f"--fixes {first['id']}, or a person clears it: claunch milestone "
                    f"deferred-clear --job {first['id']} --by <user> --why ...")}


def enqueue_deferred(cfg: dict, worktree: str, merge: str, scope: str,
                     owner: Optional[str] = None, queue=None) -> Tuple[str, str]:
    """Queue the deferred build of ``merge``: ``(job id, "")``, or ``("",
    why not)``. A refusal leaves the merge as it is -- it is written on
    MILESTONE MERGED instead."""
    if not cfg.get("on"):
        return "", ""
    if not cfg.get("command"):
        return "", "not queued: the epic records no build_command"
    owner = os.environ.get("CLAUNCH_SESSION", "") if owner is None else owner
    if not owner:
        return "", "not queued: no CLAUNCH_SESSION to own it"
    try:
        job = _deferred_queue(queue).enqueue_command(
            worktree, merge, scope, owner, cfg["command"], timeout=DEFERRED_BUILD_TIMEOUT,
            checkout=cfg.get("checkout") or "")
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        return "", f"not queued: {exc}"
    return job["id"], ""


def deferred_clear(board, name: str, job: str, *, by: str, why: str, queue=None) -> dict:
    """A person lets go of a failed deferred build (claunch-8nhve): the job's
    verdict moves to its history (``cancel --failed``) and
    ``DEFERRED CLEARED`` goes on its issue with who and why."""
    if not str(by or "").strip():
        raise MilestoneError("deferred-clear: --by names who cleared it (it goes on the board)")
    if not str(why or "").strip():
        raise MilestoneError("deferred-clear: --why gives the grounds")
    find_epic(board, name)
    q = _deferred_queue(queue)
    try:
        row = q.get(job)
    except ValueError as exc:
        raise MilestoneError(f"deferred-clear: {job}: {exc}")
    if row.get("kind") != "command":
        raise MilestoneError(f"deferred-clear: {job} is a sweep job, not a deferred build")
    try:
        q.cancel(job, f"cleared by {by.strip()}: {why.strip()}", failed=True)
    except ValueError as exc:
        raise MilestoneError(f"deferred-clear: {job}: {exc}")
    board.comment(row["issue"], f"{DEFERRED_CLEARED} @ {row['sha']} \u2014 job {job} by "
                                f"{by.strip()}: {why.strip()}")
    return {"job": job, "sha": row["sha"], "issue": row["issue"], "cleared": True}


def _merged_text(*, base: str, worker: str, merge: str, branch: str, was: str,
                 assignee: str, fetched: str = "", unverified: str = "",
                 verify=(), recovered: bool = False, deferred: str = "",
                 fixes=()) -> str:
    return (f"{MERGED}\n- design base: {base}\n- worker result: {worker}\n"
            f"- merge: {merge}\n- integration branch: {branch} (was {was})\n"
            f"- worker: {assignee or '-'}"
            + (f"\n- fetched: {fetched}" if fetched else "")
            + (f"\n- unverified: {unverified.strip()}" if unverified.strip() else "")
            + "".join(f"\n- verify: {verify_line(v)}" for v in verify or ())
            + (f"\n- deferred build: {deferred}" if deferred else "")
            + "".join(f"\n- fixes: {f}" for f in fixes or ())
            + ("\n- recovered: the board writes were finished by a re-call; the "
               "merge was tested when it was made" if recovered else ""))


def _merged_here(worktree: str, name: str, scope: str, head: str, worker: str) -> bool:
    """Whether ``head`` is this scope's milestone merge of ``worker``: a
    merge commit whose second parent is ``worker`` and whose subject is the
    one :func:`integrate` writes."""
    got = _git(worktree, "log", "-1", "--format=%P%x00%s", head, check=False).stdout
    parents, _, subject = got.strip().partition("\x00")
    ps = parents.split()
    return (len(ps) == 2 and ps[1] == worker
            and subject.startswith(f"milestone {name}: merge {scope} ("))


def _last_assigned(board, scope: str) -> str:
    """The worker the scope's last ``MILESTONE ASSIGNED`` comment names."""
    for t in reversed(_comments(board, scope)):
        if t.startswith(ASSIGNED + ":"):
            return (t[len(ASSIGNED) + 1:].split() or [""])[0]
    return ""


def _recover(board, scope: str, row: dict, *, worktree: str, branch: str, head: str,
             base: str, worker: str, fetched: str, unverified: str,
             verify=(), deferred: Optional[dict] = None, fixes=(),
             owner: Optional[str] = None, queue=None) -> dict:
    """Finish the board writes of a merge already on the branch. A scope
    still claimed is not touched (:func:`integrate` answers ``claimed``
    before reaching here, claunch-5vnz8)."""
    if _claimed_by(row):
        raise MilestoneError(f"{scope}: claimed by {_claimed_by(row)}; the worker "
                             "releases it before the board writes are finished")
    assignee = str(row.get("assignee") or "")
    was = _git(worktree, "rev-parse", f"{head}^1").stdout.strip()
    if row.get("status") != "closed":
        _close_unassigned(board, scope, f"merged into {branch} at {head}",
                          assignee=assignee)
    # The same job as the first call's when it queued one: one per commit.
    job, not_queued = enqueue_deferred(deferred or {}, worktree, head, scope,
                                       owner=owner, queue=queue)
    board.comment(scope, _merged_text(base=base, worker=worker, merge=head,
                                      branch=branch, was=was,
                                      assignee=assignee or _last_assigned(board, scope),
                                      fetched=fetched, unverified=unverified,
                                      verify=verify, recovered=True,
                                      deferred=job or not_queued, fixes=fixes))
    return {"scope": scope, "result": "merged", "recovered": True, "head": was,
            "base": base, "worker": worker, "merge": head,
            **({"deferred_build": {"job": job} if job else {"error": not_queued}}
               if job or not_queued else {}),
            **({"fetched": fetched} if fetched else {})}


def integrate(board, name: str, scope: str, *args, **kw) -> dict:
    """:func:`_integrate_impl`, with the :data:`LABEL_AWAITING_INTEGRATE`
    label taken off the scope whatever the answer is (merged/failed/held/
    deferred, or a refusal raised) -- except ``stale``, where nothing was
    written and the scheduler runs it again (claunch-0d6c2)."""
    known: Dict[str, bool] = {}
    try:
        out = _integrate_impl(board, name, scope, *args, _awaiting=known, **kw)
    except Exception:
        clear_awaiting_integrate(board, scope, known=known.get("present"))
        raise
    if out.get("result") != "stale":
        clear_awaiting_integrate(board, scope, known=known.get("present"))
    return out


def _integrate_impl(board, name: str, scope: str, *, worktree: str, branch: str,
                    worker_sha: str, base_sha: str, test_cmd: str,
                    scratch: Optional[str] = None, partial: bool = False,
                    limit: int = DEFAULT_FAIL_LIMIT, timeout: int = 3600,
                    unverified: str = "", worker_ref: str = "", remote: str = "origin",
                    verify=(), fixes=(), owner: Optional[str] = None, _queue=None,
                    _awaiting: Optional[dict] = None) -> dict:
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
    written; run it again).

    ``partial`` is a scope whose function is unfinished. A result checked only
    as far as the worker's machine allows (no cmake or MSVC there) is not
    partial: it merges, and ``unverified`` names what was not checked on the
    ``MILESTONE MERGED`` comment for the engine build to confirm
    (claunch-84jf1).

    ``verify`` are the result's verify items (claunch-hj97k.1): each a
    ``<what>::automation:<test>|dump:<command>|visual`` text (or an item
    :func:`parse_verify` returned), written as ``- verify:`` lines on the
    ``MILESTONE MERGED`` comment for the play check to run on an integration
    HEAD whose engine build passed (:func:`verify_items`). One that does not
    parse raises before anything is read or written.

    ``worker_ref`` is the scope branch the worker pushed (claunch-u5ql1): the
    worker may be on another host, so the result comes in by ``remote`` and
    full SHA only (``docs/remote-commit-protocol.md``). Before anything else
    the integration worktree fetches that branch and requires its tip to be
    ``worker_sha`` exactly (:func:`commit_ref.check_received`); a miss raises
    with the protocol's ``NOT FOUND`` line and writes nothing. Without it the
    worker's commit must already be in this clone -- the same-clone shortcut
    of a worker on the scheduler's own machine.

    The deferred build (claunch-8nhve, :func:`deferred_config`): with the
    planner's ``deferred_build`` on, a merge queues the epic's
    ``build_command`` for the merge commit on the delayed sweep queue, owned
    by ``owner`` (default ``$CLAUNCH_SESSION``), and MILESTONE MERGED names
    the job (``- deferred build:``). With ``hold_merges`` on, a failed one on
    the branch that nothing cleared holds every new merge (``held``, stage
    ``deferred-failed``) except one whose ``fixes`` names it."""
    verify = [v if isinstance(v, dict) else parse_verify(v) for v in verify or ()]
    fixes = [str(f).strip() for f in fixes or () if str(f).strip()]
    epic_shown: dict = {}
    row = _scope(board, name, scope, epic_shown=epic_shown)
    labels = _labels(row)
    if _awaiting is not None:
        _awaiting["present"] = LABEL_AWAITING_INTEGRATE in labels
    # One ``show`` of the scope answers both its comments and its dependents
    # (the sub-issues below): a relayed board pays one round trip per read.
    shown = board.show(scope)
    has_merged = any(str(c.get("text") or "").startswith(MERGED)
                     for c in shown.get("comments") or [])
    if row.get("status") == "closed" and has_merged:
        raise MilestoneError(f"{scope}: already closed")
    if partial or {LABEL_RECONCILE, LABEL_DECISION, LABEL_HOLD} & set(labels):
        if not partial and LABEL_RECONCILE not in labels and LABEL_DECISION in labels:
            # claunch-blpc2: name the label and the one command that clears
            # it -- hold --release does not, and the hold list does not show it.
            clear = decision_clear_command(name, scope)
            return {"scope": scope, "result": "held", "label": LABEL_DECISION, "clear": clear,
                    "why": f"it waits on a decision (label {LABEL_DECISION}; clear with: {clear})"}
        why = ("a partial result is not merged" if partial else
               "a reconcile request is open" if LABEL_RECONCILE in labels else
               "the scheduler holds it: a question to the user is open")
        return {"scope": scope, "result": "held", "why": why}
    claimed = _claimed_by(row)
    if claimed:
        # bd lets only the holder of a live claim (in_progress + assignee)
        # change its assignee, and the close below clears it first
        # (claunch-5vnz8): nothing is tested or merged until the worker
        # releases it. The re-call recovery (_recover) is behind this too.
        return {"scope": scope, "result": "held", "stage": "claimed",
                "holder": claimed, "uncounted": True,
                "why": (f"{claimed} still claims {scope} (in_progress): the worker "
                        f"releases it first -- claunch beads update {scope} --status "
                        "open (the assignee stays)")}
    subs = open_subissues(shown)
    if subs:
        # A worker may make sub-issues under its scope without limit (the
        # user's decision, th-acf77d m-6b4287c1, 2026-12-09); the scope closes
        # only once they are closed, or they would stay open under a closed
        # scope that nothing reads (state and ready see the epic's direct
        # children only). Work the worker hands on is a partial result, and
        # the scheduler makes the follow-up scope (claunch-po8mi).
        ids = " ".join(s["id"] for s in subs)
        return {"scope": scope, "result": "held", "stage": "subissues",
                "subissues": subs, "uncounted": True,
                "commands": [f"claunch beads close {s['id']} --reason \"<what closed it>\""
                             for s in subs],
                "why": (f"{len(subs)} sub-issue(s) of {scope} still open ({ids}): the "
                        "worker closes each (claunch beads close <id>) or reports the "
                        "rest as a partial result")}
    have = _git(worktree, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
    if have != branch:
        raise MilestoneError(f"{worktree}: HEAD is {have or 'detached'}, not {branch}")
    if _git(worktree, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise MilestoneError(f"{worktree}: uncommitted changes in the integration "
                             "worktree")
    fetched = ""
    if worker_ref:
        fetched = fetch_result(worktree, remote, worker_ref, worker_sha,
                               protected=(branch,))
    for sha in (worker_sha, base_sha):
        if _git(worktree, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            raise MilestoneError(f"{sha}: no such commit in {worktree}")
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    worker_full = _git(worktree, "rev-parse", worker_sha).stdout.strip()
    base_full = _git(worktree, "rev-parse", base_sha).stdout.strip()
    if _merged_here(worktree, name, scope, head, worker_full):
        # A call that merged and then failed writing the board (claunch-bcbtp):
        # the branch already holds this scope's merge of this result, so the
        # test is not run again -- only the board writes are finished.
        return _recover(board, scope, row, worktree=worktree, branch=branch,
                        head=head, base=base_full,
                        worker=worker_full, fetched=fetched, unverified=unverified,
                        verify=verify, deferred=deferred_config(board, name, epic_shown),
                        fixes=fixes, owner=owner, queue=_queue)
    if row.get("status") == "closed":
        raise MilestoneError(f"{scope}: already closed (no {MERGED} comment, and "
                             f"{branch} is not its merge of {worker_full[:12]})")
    deferred = deferred_config(board, name, epic_shown)
    hold = deferred_hold(deferred, worktree, head, fixes, queue=_queue)
    if hold is not None:
        return {"scope": scope, "head": head, **hold}
    old = _older_than_assignment(board, scope, worktree, head, worker_full)
    if old:
        return {"scope": scope, "result": "held", "older": old,
                "why": (f"{len(old)} commit(s) authored before the assignment "
                        f"({', '.join(c[:12] for c in old)}): adopting existing "
                        "commits needs the user's approval "
                        f"(claunch milestone adopt {scope} --commits ... --by <user>)")}

    outside_warning, out_files = "", []
    if is_direct(row):
        # A direct scope has no planner packet: the files the request named
        # (its DESIGN direct line) and its OUTSIDE ALLOWLIST records are the
        # allowlist, and a result reaching past them fails like a candidate.
        out = direct_outside(board, scope, worktree, head, worker_full)
        stops = _outside_stops(board, name, scope, out) if out else []
        if stops:
            detail = (f"@ {head[:12]}...{worker_full[:12]}: scope:direct result "
                      f"touches files outside its allowlist that it may not edit: "
                      f"{'; '.join(s['path'] + ' (' + s['why'] + ')' for s in stops)} "
                      f"(claunch milestone outside {scope} --paths ... checks them)")
            return {"scope": scope, "result": "failed", "stage": "allowlist",
                    "head": head, "outside": out, "stops": stops,
                    **record_failure(board, name, scope, "candidate", detail, limit=limit)}
        # Outside the allowlist, not excluded and not another scope's: a
        # warning on the board and in the result, the merge goes on.
        out_files = out
        outside_warning = (f"{OUTSIDE_WARNING}: {', '.join(out)} @ "
                           f"{head[:12]}...{worker_full[:12]} — "
                           "not in the scope's allowlist, no excluded glob or other "
                           "scope's allowlist covers them (integrate)") if out else ""

    tmp, ck = _temp_path(worktree, "c")

    def run() -> dict:
        try:
            _temp_checkout(worktree, tmp, head)
        except SetupFailed as exc:
            # The repository's create hook failed: the environment, not the
            # scope -- recorded uncounted (claunch-7rmck).
            board.comment(scope, f"{CANDIDATE_SETUP_FAILED}: @ {head[:12]}: {exc} — "
                                 "후보 checkout 의 worktree 생성 훅이 실패했다, 범위 실패로 "
                                 "세지 않는다")
            return {"scope": scope, "result": "failed", "stage": "setup",
                    "uncounted": True, "head": head, "why": str(exc),
                    **failures(board, scope)}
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
        failed = _run_candidate_tests(test_cmd, tmp, timeout)
        if failed is not None:
            command, test = failed
            base = (_base_known_failed(board, name, head)
                    or _base_control(worktree, head, test_cmd, timeout))
            # The candidate's own command, exit and tail travel with the
            # result whatever the base says (claunch-5psuz: a test-base answer
            # carried only the base's tail).
            out = {"scope": scope, "result": "failed", "head": head,
                   "candidate": candidate, "command": command,
                   "exit": test.returncode,
                   "tail": _tail(test.stdout + "\n" + test.stderr), "base": base}
            if base["result"] == "failed":
                return {**out, "stage": "test-base", "uncounted": True,
                        **_record_base_failure(board, name, scope, head, candidate,
                                               command, test, base)}
            detail = (f"@ {head[:12]} + {worker_full[:12]} = {candidate[:12]}: "
                      f"`{command}` exit {test.returncode} "
                      f"(base 대조: {_base_line(base)})\n"
                      + _tail(test.stdout + "\n" + test.stderr))
            return {**out, "stage": "test",
                    **record_failure(board, name, scope, "candidate", detail,
                                     limit=limit)}
        if _git(worktree, "rev-parse", "HEAD").stdout.strip() != head:
            return {"scope": scope, "result": "stale", "head": head,
                    "candidate": candidate}
        _git(worktree, "merge", "--ff-only", candidate)
        # The board follows the branch (claunch-bcbtp). A close the board
        # refuses puts the branch back where it was, so the two never part;
        # a refused MERGED comment after the close leaves a re-call to finish.
        worker = str(row.get("assignee") or "")
        try:
            _close_unassigned(board, scope, f"merged into {branch} at {candidate}",
                              assignee=worker)
            # The worker releases its claim by status only and keeps the
            # assignee (claunch-5vnz8); an empty one falls back to the
            # scope's last assignment.
            worker = worker or _last_assigned(board, scope)
        except Exception as exc:  # noqa: BLE001 -- any board failure, reported
            reverted = _git(worktree, "rev-parse", "HEAD").stdout.strip() == candidate \
                and _git(worktree, "reset", "--hard", "--quiet", head,
                         check=False).returncode == 0
            restored = _restore_assignee(board, scope, worker)
            return {"scope": scope, "result": "failed", "stage": "board-close",
                    "head": head, "merge": candidate, "error": str(exc),
                    "reverted": reverted, "assignee_restored": restored,
                    "uncounted": True}
        job, not_queued = enqueue_deferred(deferred, worktree, candidate, scope,
                                           owner=owner, queue=_queue)
        try:
            if outside_warning:
                board.comment(scope, outside_warning)
            board.comment(scope, _merged_text(base=base_full, worker=worker_full,
                                              merge=candidate, branch=branch, was=head,
                                              assignee=worker, fetched=fetched,
                                              unverified=unverified, verify=verify,
                                              deferred=job or not_queued, fixes=fixes))
        except Exception as exc:  # noqa: BLE001
            return {"scope": scope, "result": "failed", "stage": "board-comment",
                    "head": head, "merge": candidate, "error": str(exc),
                    "uncounted": True,
                    "why": "merged and closed; call integrate again to write MERGED"}
        return {"scope": scope, "result": "merged", "head": head,
                "base": base_full, "worker": worker_full, "merge": candidate,
                **({"fetched": fetched} if fetched else {}),
                **({"unverified": unverified.strip()} if unverified.strip() else {}),
                **({"verify": [verify_line(v) for v in verify]} if verify else {}),
                **({"deferred_build": {"job": job} if job else {"error": not_queued}}
                   if job or not_queued else {}),
                **({"fixes": fixes} if fixes else {}),
                **({"outside_warning": out_files} if outside_warning else {})}

    try:
        out = run()
    finally:
        _drop_checkout(worktree, tmp)
    return {**out, "checkout": ck}


# --------------------------------------------------------------------------- #
# verify items: what a play check runs after the engine build (claunch-hj97k.1)
# --------------------------------------------------------------------------- #

#: The ways a verify item is checked: an Automation test the play check runs
#: by name, a dump command whose output is read, or a person looking at the
#: screen.
VERIFY_KINDS = ("automation", "dump", "visual")
PLAY_VERIFIED = "PLAY VERIFIED"
PLAY_WAIVED = "PLAY WAIVED"
VERIFY_RESULTS = ("passed", "failed")
#: The label a follow-up scope made from a failed item carries, with the item.
LABEL_PLAY_OF = "play-of:"
#: How many trailing lines of an evidence file go on the board.
EVIDENCE_LINES = 40
#: ``<what>::<kind>[:<arg>]`` -- the first ``::`` followed by a known kind
#: splits it, so a test or command naming ``Foo::Bar`` stays in one piece.
_VERIFY_SPEC = re.compile(r"^(.*?)::\s*(automation|dump|visual)\b(?::(.*))?$", re.S)
#: A ``MILESTONE MERGED`` field line (``- <key>: <value>``); the lines after
#: one that are not fields continue its value.
_FIELD_LINE = re.compile(r"^- ([a-z][a-z ]*): ?(.*)$")
_ITEM_ID = re.compile(r"^(\S+):([0-9a-f]{7}):v([0-9]+)$")
_VERIFIED_LINE = re.compile(rf"^{PLAY_VERIFIED} @ ([0-9a-f]{{7,40}}): (\S+)")
_PLAY_FAILED_LINE = re.compile(rf"^{PLAY_FAILED}:\s*@\s*([0-9a-f]{{7,40}})\s+(\S+)")
_WAIVED_LINE = re.compile(rf"^{PLAY_WAIVED}: (\S+)")
_FOLLOWUP_LINE = re.compile(r"^- followup: (\S+)", re.M)
_HEAD = re.compile(r"^[0-9a-f]{7,40}$")


def parse_verify(text: str) -> dict:
    """One ``--verify`` value: ``<what>::automation:<test>``,
    ``<what>::dump:<command>`` or ``<what>::visual``. Answers
    ``{what, kind, arg}``; anything else raises :class:`MilestoneError`."""
    raw = str(text or "").strip()
    m = _VERIFY_SPEC.match(raw)
    if not m:
        raise MilestoneError(
            f"--verify {raw!r}: \"<what>::automation:<test>\", \"<what>::dump:<command>\" "
            "or \"<what>::visual\"")
    what = " ".join(m.group(1).split())
    kind = m.group(2)
    arg = " ".join(str(m.group(3) or "").split())
    if not what:
        raise MilestoneError(f"--verify {raw!r}: say what is checked before '::'")
    if kind == "visual" and arg:
        raise MilestoneError(f"--verify {raw!r}: visual takes nothing after it")
    if kind != "visual" and not arg:
        raise MilestoneError(f"--verify {raw!r}: {kind} names the "
                             + ("test" if kind == "automation" else "command"))
    return {"what": what, "kind": kind, "arg": arg}


def verify_method(item: dict) -> str:
    """``automation:<test>``, ``dump:<command>`` or ``visual``."""
    return item["kind"] + (f":{item['arg']}" if item.get("arg") else "")


def verify_line(item: dict) -> str:
    """The value of the item's ``- verify:`` line on ``MILESTONE MERGED``."""
    return f"{item['what']} :: {verify_method(item)}"


def _merged_fields(text: str) -> List[Tuple[str, str]]:
    """The ``(key, value)`` fields of one ``MILESTONE MERGED`` comment, in
    order; a value runs on over the lines that are not fields (a multi-line
    ``--unverified`` text)."""
    out: List[Tuple[str, str]] = []
    for ln in text.split("\n")[1:]:
        m = _FIELD_LINE.match(ln)
        if m:
            out.append((m.group(1), m.group(2)))
        elif out:
            out[-1] = (out[-1][0], out[-1][1] + "\n" + ln)
    return [(k, v.strip()) for k, v in out]


def _merged_items(scope: str, text: str) -> List[dict]:
    """The verify items one ``MILESTONE MERGED`` comment carries. Its
    ``- verify:`` lines are read as written; an ``- unverified:`` text (what
    the worker's machine could not check, claunch-84jf1 -- the comments
    written before verify items existed among them) is one ``visual`` item.
    The id is ``<scope>:<merge sha, 7>:v<n>``, ``n`` counting the items of
    this comment in its order: a second ``MILESTONE MERGED`` on the scope (a
    re-integration) has its own merge sha, so no id ever moves."""
    fields = _merged_fields(text)
    merge = next((v for k, v in fields if k == "merge" and _HEAD.match(v)), "")
    if not merge:
        return []
    items: List[dict] = []
    for key, value in fields:
        if key == "verify":
            m = re.match(r"^(.*?) :: (automation|dump|visual)(?::(.*))?$", value, re.S)
            if not m:
                continue
            item = {"what": m.group(1).strip(), "kind": m.group(2),
                    "arg": str(m.group(3) or "").strip(), "source": "verify"}
        elif key == "unverified" and value:
            item = {"what": " ".join(value.split()), "kind": "visual", "arg": "",
                    "source": "unverified"}
        else:
            continue
        n = len(items) + 1
        items.append({"id": f"{scope}:{merge[:7]}:v{n}", "scope": scope,
                      "merge": merge, **item, "method": verify_method(item)})
    return items


def _item_state(item: dict, texts: List[str]) -> dict:
    """``item`` with its state from the scope's comment texts: ``waived``
    once a ``PLAY WAIVED`` names it; else the last of its ``PLAY VERIFIED``
    / ``PLAY FAILED`` records decides ``verified`` or ``failed``; else
    ``open``. ``followups`` are the scopes its failures made; ``failures``
    counts the fix attempts its ``PLAY FAILED`` records stand for (the
    scheduler's play-fail limit, claunch-hj97k.3): one per distinct follow-up
    scope they name -- a failure at a new HEAD while the same follow-up is
    still open is the same attempt, not another -- and one per HEAD for a
    record that names no follow-up."""
    state, head, followups, waived = "open", "", [], None
    attempts: List[str] = []
    bare: List[str] = []   # HEADs of the records that name no follow-up
    for t in texts:
        m = _WAIVED_LINE.match(t)
        if m and m.group(1) == item["id"]:
            waived = t
            continue
        m = _VERIFIED_LINE.match(t)
        if m and m.group(2) == item["id"]:
            state, head = "verified", m.group(1)
            continue
        m = _PLAY_FAILED_LINE.match(t)
        if m and m.group(2) == item["id"]:
            state, head = "failed", m.group(1)
            made = _FOLLOWUP_LINE.findall(t)
            followups += made
            if made:
                attempts.append(made[0])
            elif not any(_same_commit(h, m.group(1)) for h in bare):
                bare.append(m.group(1))
    if waived is not None:
        state = "waived"
    return {**item, "state": state, "head": head, "followups": followups,
            "failures": len(set(attempts)) + len(bare), "open": state in ("open", "failed")}


def verify_items(board, name: str, *, everything: bool = False) -> List[dict]:
    """The verify items of milestone ``name``: every item on the
    ``MILESTONE MERGED`` comments of its closed scopes, with its state
    (:func:`_item_state`). Only the open ones (``open`` and ``failed`` -- a
    failed item stays open until a later check passes or a person waives it)
    unless ``everything``. Reads only."""
    board = _snapshot(board)
    epic = find_epic(board, name)["id"]
    closed = [r for r in children(board, name, epic)
              if is_scope(r) and r.get("status") == "closed"]
    _prefetch(board, [r["id"] for r in closed])
    out: List[dict] = []
    for r in closed:
        texts = _comments(board, r["id"])
        for t in texts:
            if t.startswith(MERGED):
                for item in _merged_items(r["id"], t):
                    item = _item_state(item, texts)
                    if everything or item["open"]:
                        out.append(item)
    return out


def _verify_item(board, name: str, item_id: str) -> dict:
    """The item ``item_id`` of milestone ``name``, any state."""
    m = _ITEM_ID.match(str(item_id or "").strip())
    if not m:
        raise MilestoneError(f"{item_id!r}: an item id is <scope>:<merge sha, 7>:v<n> "
                             "(claunch milestone verify list)")
    _scope(board, name, m.group(1))
    texts = _comments(board, m.group(1))
    for t in texts:
        if t.startswith(MERGED):
            for item in _merged_items(m.group(1), t):
                if item["id"] == item_id:
                    return _item_state(item, texts)
    raise MilestoneError(f"{item_id}: no such verify item on {m.group(1)}")


def evidence_text(value: str, *, lines: int = EVIDENCE_LINES) -> str:
    """``--evidence``: a file's last ``lines`` lines (with its path) when it
    names a file, else the text itself."""
    raw = str(value or "").strip()
    if raw and os.path.isfile(raw):
        with open(raw, encoding="utf-8", errors="replace") as fh:
            body = _tail(fh.read(), lines)
        return f"(file {raw}, last {lines} lines)\n{body}"
    return raw


def record_verify(board, name: str, item_id: str, result: str, *, head: str,
                  evidence: str, paths=(), by: str = "") -> dict:
    """Record one play check of a verify item at integration HEAD ``head``.

    ``passed``: ``PLAY VERIFIED @ <head>: <item>`` on the item's scope, with
    the evidence. ``failed``: a follow-up direct scope (:data:`LABEL_DIRECT`)
    under the epic -- the failed item, the evidence and the item's scope in
    its body, the item's scope's allowlist (or ``paths``) as its own, the
    check made to wait on it -- then a ``play`` failure on the item's scope
    (:func:`record_failure`, never counted toward the defer limit) naming the
    follow-up. The same item failing again at the same head makes nothing
    (``repeat``); failing again at another head while a follow-up it made is
    still open makes no second scope -- that follow-up gets the new head and
    evidence as a comment and the scope its ``play`` failure (``reused``; a
    follow-up is known by the item's PLAY FAILED lines and by its
    ``play-of:<item>`` label). A failure on a milestone already on master is
    refused, nothing written. A result that is neither (the play check found no test) is
    not recorded: the item stays open. Open to an agent: the verifier session
    records its own checks."""
    if result not in VERIFY_RESULTS:
        raise MilestoneError(f"--result {result!r}: passed or failed (a check that ran "
                             "nothing is not recorded; the item stays open)")
    head = str(head or "").strip().lower()
    if not _HEAD.match(head):
        raise MilestoneError(f"--head {head!r}: the integration HEAD the check ran on "
                             "(7-40 hex)")
    evidence = str(evidence or "").strip()
    if not evidence:
        raise MilestoneError("--evidence: what the check showed (text or a file)")
    item = _verify_item(board, name, item_id)
    scope = item["scope"]
    if item["state"] == "waived":
        raise MilestoneError(f"{item_id}: waived already; nothing to record")
    who = f" (by {by.strip()})" if str(by or "").strip() else ""
    if result == "passed":
        if item["state"] == "verified" and _same_commit(item["head"], head):
            return {"item": item_id, "result": "passed", "repeat": True,
                    "state": "verified", "head": item["head"]}
        board.comment(scope, f"{PLAY_VERIFIED} @ {head}: {item_id}{who}\n"
                             f"- what: {item['what']}\n- method: {item['method']}\n"
                             f"- evidence: {evidence}")
        return {"item": item_id, "result": "passed", "repeat": False,
                "state": "verified", "head": head, "scope": scope}
    epic = find_epic(board, name)["id"]
    if _on_master(board, epic):
        # The checks close before confirm (.2); a landed milestone takes no
        # follow-up scope, as confirm_request and report_problem refuse too.
        raise MilestoneError(f"{name} is on master already: a failure after landing "
                             "is a new issue, not a follow-up scope of this milestone")
    for t in _comments(board, scope):
        m = _PLAY_FAILED_LINE.match(t)
        if m and m.group(2) == item_id and _same_commit(m.group(1), head):
            return {"item": item_id, "result": "failed", "repeat": True,
                    "state": "failed", "head": head, "scope": scope,
                    "followup": (_FOLLOWUP_LINE.findall(t) or [""])[0]}
    kids = children(board, name, epic)
    # A follow-up made by a call that failed before its PLAY FAILED line was
    # written is still found by its play-of label, so a retry reuses it.
    labelled = [r["id"] for r in kids if f"{LABEL_PLAY_OF}{item_id}" in _labels(r)]
    known = list(dict.fromkeys(list(item["followups"]) + labelled))
    open_followup = next((f for f in known if _still_open(board, f)), "")
    if open_followup:
        # The item failed again before its follow-up landed: the same fix is
        # still pending, so that scope hears of it instead of a second one.
        board.comment(open_followup, f"{PLAY_FAILED} again @ {head}: {item_id}{who}\n"
                                     f"- evidence: {evidence}")
        rec = record_failure(board, name, scope, "play",
                             f"@ {head} {item_id}{who}\n- what: {item['what']}\n"
                             f"- method: {item['method']}\n- evidence: {evidence}\n"
                             f"- followup: {open_followup}")
        return {"item": item_id, "result": "failed", "repeat": False, "reused": True,
                "state": "failed", "head": head, "scope": scope,
                "followup": open_followup, "counted": rec["counted"],
                "deferred": rec["deferred"]}
    allow = list(dict.fromkeys(_split(" ".join(paths or [])))) or allowlist_of(board, scope)
    if not allow:
        raise MilestoneError(f"{item_id}: {scope} records no allowlist; name the files "
                             "the follow-up may touch (--paths)")
    checks = [r["id"] for r in kids if is_check(r)]
    followup = board.create(
        f"확인 실패 후속: {item['what'][:60]}", parent=epic,
        labels=[f"spec:{name}", LABEL_DIRECT, f"{LABEL_PLAY_OF}{item_id}"],
        description=(f"## 목표\n확인 항목 {item_id} 이 통합 HEAD {head} 의 실행 확인에서 "
                     f"실패했다. 이 실패를 고친다.\n- 항목: {item['what']}\n"
                     f"- 방식: {item['method']}\n- 원 범위: {scope} (병합 {item['merge']})\n\n"
                     f"## 증거\n{evidence}\n\n"
                     f"## 설계\ngds6 프레임 없음({LABEL_DIRECT}, 확인 실패 후속). 이 본문이 "
                     "명세다.\n\n"
                     f"## 건드릴 파일\n허용 파일: {', '.join(allow)}\n\n"
                     f"## 출처\nclaunch milestone verify record {item_id} --result failed"
                     f" --head {head}{who}"))
    board.comment(followup, f"{DESIGN} direct @ 기준 커밋 없음\n"
                            f"- gds6 프레임 없음({LABEL_DIRECT}, 확인 항목 {item_id} 실패 후속)\n"
                            f"허용 파일: {', '.join(allow)}")
    for check in checks:
        board.dep_add(check, followup)
    rec = record_failure(board, name, scope, "play",
                         f"@ {head} {item_id}{who}\n- what: {item['what']}\n"
                         f"- method: {item['method']}\n- evidence: {evidence}\n"
                         f"- followup: {followup}")
    return {"item": item_id, "result": "failed", "repeat": False, "reused": False,
            "state": "failed", "head": head, "scope": scope, "followup": followup,
            "allowlist": allow, "counted": rec["counted"], "deferred": rec["deferred"]}


def _still_open(board, issue: str) -> bool:
    """Whether follow-up ``issue`` is on the board and not closed (one the
    board no longer answers for is not waited on)."""
    try:
        return str(board.show(issue).get("status") or "") != "closed"
    except MilestoneError:
        return False


def waive_verify(board, name: str, item_id: str, *, why: str, by: str) -> dict:
    """A person waives a verify item: ``PLAY WAIVED: <item> (by <by>): <why>``
    on its scope; the item is no longer open. The permissions table keeps an
    agent from calling it (``milestone.verify.waive``, the CLI's check)."""
    if not str(why or "").strip():
        raise MilestoneError("verify waive: --why says why the item needs no check "
                             "(it goes on the board)")
    if not str(by or "").strip():
        raise MilestoneError("verify waive: --by names the person who waives it")
    item = _verify_item(board, name, item_id)
    if item["state"] == "waived":
        return {"item": item_id, "waived": False, "state": "waived",
                "note": "waived already; nothing written"}
    board.comment(item["scope"], f"{PLAY_WAIVED}: {item_id} (by {by.strip()}): "
                                 f"{' '.join(why.split())}")
    return {"item": item_id, "waived": True, "state": "waived", "scope": item["scope"]}


# --------------------------------------------------------------------------- #
# the verifier (claunch-hj97k.3): what it checks, where, and how a play-check
# result reads against the open items
# --------------------------------------------------------------------------- #

#: Epic comment the verifier leaves after judging one play-check result:
#: ``PLAY CHECK RUN @ <head>: <status> ...`` with the counts and, when the
#: result confirmed nothing, why.
PLAY_CHECK_RUN = "PLAY CHECK RUN"
#: Epic comment the verifier leaves when it takes a request, before the
#: play-check runs: ``PLAY CHECK STARTED @ <head>``. The scheduler's
#: mid-dispatch check sends no second request for a HEAD that has one of
#: these or a ``PLAY CHECK RUN`` (:func:`play_check_state`).
PLAY_CHECK_STARTED = "PLAY CHECK STARTED"
_CHECK_LINE = re.compile(rf"^({PLAY_CHECK_RUN}|{PLAY_CHECK_STARTED}) @ ([0-9a-f]{{7,40}})")
_COUNT = re.compile(r"\b(" + "|".join(("passed", "failed", "missing", "judge", "visual"))
                    + r") (\d+)\b")
#: The branch of the verifier's own checkout of the integration HEAD.
VERIFY_BRANCH = "milestone/{name}-verify"
#: Play-check statuses whose tests[] decide nothing: the run did not finish
#: (``timeout`` -- its finished tests are evidence only), matched no test
#: (``no_tests``), broke (``error``), or could not build the editor
#: (``build_failed``). Every item stays open (``missing``).
PLAY_CHECK_UNCONFIRMED = ("timeout", "no_tests", "error", "build_failed")
#: The statuses whose tests[] are read item by item.
PLAY_CHECK_DECIDED = ("passed", "failed")
#: What a judged item comes out as: recorded as passed / failed, left open
#: (``missing``), read by the verifier from a dump output (``judge``), or a
#: screenshot card for a person (``visual``).
JUDGE_VERDICTS = ("passed", "failed", "missing", "judge", "visual")
#: The placeholder a ``play_check_command`` may carry for the dump commands
#: of the open ``dump:`` items: replaced by `` --exec "<command>"`` per item.
EXEC_PLACEHOLDER = "{exec}"


def verify_branch(name: str) -> str:
    return VERIFY_BRANCH.format(name=name)


def play_check_state(board, epic: str, head: str) -> dict:
    """What the epic records of the play check at ``head``: ``checked`` is
    ``run`` (a ``PLAY CHECK RUN`` line -- its first line and counts come
    along), ``started`` (only a ``PLAY CHECK STARTED`` line: a verifier took
    the request and has not reported, or ended before it did) or ``""``."""
    run, started = "", False
    for t in _comments(board, epic):
        m = _CHECK_LINE.match(t)
        if not (m and _same_commit(m.group(2), head)):
            continue
        if m.group(1) == PLAY_CHECK_RUN:
            run = t.splitlines()[0]
        else:
            started = True
    counts = {k: int(v) for k, v in _COUNT.findall(run.split(":", 1)[-1])} if run else {}
    return {"checked": "run" if run else "started" if started else "",
            "run": run, "counts": counts}


def verify_start(board, name: str, *, head: str) -> dict:
    """The verifier takes a request for ``head``: ``PLAY CHECK STARTED @
    <head>`` on the epic, unless the epic already has a STARTED or a
    ``PLAY CHECK RUN`` line for it (then nothing is written). ``checked``
    is what was there before (:func:`play_check_state`): ``run`` means the
    check of that HEAD is on the board already and is not run again."""
    head = str(head or "").strip().lower()
    if not _HEAD.match(head):
        raise MilestoneError(f"--head {head!r}: the integration HEAD (7-40 hex)")
    epic = find_epic(board, name)["id"]
    st = play_check_state(board, epic, head)
    wrote = not st["checked"]
    if wrote:
        board.comment(epic, f"{PLAY_CHECK_STARTED} @ {head}")
    return {"head": head, "started": wrote, **st}


def play_check_target(board, name: str) -> dict:
    """What the verifier checks: the integration branch's HEAD in the
    planner's repository, the epic's ``play_check_command`` and the open
    verify items. ``ready`` is false -- with ``why`` -- when the epic records
    a ``build_command`` and that HEAD has no ``ENGINE BUILD passed`` (the
    check runs only on a built HEAD), or the branch does not exist. No
    ``play_check_command`` is ``command: ""``: the check is not run
    (``not-run``) and the items stay open. Reads only."""
    epic = find_epic(board, name)["id"]
    planner = planner_of(board, epic)
    repo, branch = str(planner.get("repo") or ""), str(planner.get("integration_branch") or "")
    command = str(planner.get("play_check_command") or "").strip()
    items = verify_items(board, name)
    out = {"epic": epic, "branch": branch, "verify_branch": verify_branch(name),
           "command": command, "open": len(items),
           "kinds": {k: sum(1 for i in items if i["kind"] == k) for k in VERIFY_KINDS},
           "head": "", "build": "", "ready": False, "why": "",
           "checked": "", "run": "", "counts": {}}
    if not (repo and branch):
        return {**out, "why": "planner: repo and integration_branch are required"}
    head = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}",
                check=False).stdout.strip()
    if not head:
        return {**out, "why": f"{repo}: no branch {branch} (nothing integrated yet)"}
    out["head"] = head
    out.update(play_check_state(board, epic, head))
    if not str(planner.get("build_command") or "").strip():
        out["build"] = "not-run"
    else:
        recs = _build_records(board, epic, head)
        last = recs[-1] if recs else ""
        out["build"] = ("passed" if last.startswith(f"{ENGINE_BUILD} passed")
                        else "failed" if last else "none")
        if out["build"] != "passed":
            return {**out, "why": f"no {ENGINE_BUILD} passed @ {head} (build {out['build']}): "
                                  "the play check runs on a built HEAD"}
    if not command:
        return {**out, "ready": True, "result": "not-run",
                "why": "the epic records no play_check_command: the items stay open"}
    return {**out, "ready": True}


def verify_checkout(board, name: str, *, head: str, path: str = "") -> dict:
    """The verifier's own checkout of the planner's repository on branch
    :func:`verify_branch`, moved to ``head`` (a full SHA of the integration
    branch). ``path`` defaults to ``<repo worktrees dir>/milestone-<name>-
    verify``, beside the repository's other claunch worktrees (the create
    hook's block clone works only on the repository's volume). An existing
    checkout of that branch is moved with ``reset --hard`` unless it has
    tracked changes (refused: a person's edit there is not thrown away);
    another branch there is refused. Nothing is pushed."""
    from pathlib import Path

    from . import worktree as worktree_mod

    epic = find_epic(board, name)["id"]
    planner = planner_of(board, epic)
    repo = str(planner.get("repo") or "")
    if not repo:
        raise MilestoneError("planner: repo is required")
    head = str(head or "").strip().lower()
    if not re.match(r"^[0-9a-f]{40}$", head):
        raise MilestoneError(f"--head {head!r}: the full SHA the check runs on "
                             "(claunch milestone verify target)")
    if not _git(repo, "cat-file", "-e", f"{head}^{{commit}}", check=False).returncode == 0:
        raise MilestoneError(f"{repo}: no commit {head}")
    branch = verify_branch(name)
    named = bool(path)  # --path: the person's choice (claunch-t9ska.12)
    if not path:
        root = worktree_mod.repo_root(repo) or Path(repo)
        wdir = worktree_mod.worktrees_dir(Path(root))
        wdir.mkdir(parents=True, exist_ok=True)
        worktree_mod.hide_worktrees(Path(root))
        path = str(wdir / ("milestone-" + re.sub(r"[^A-Za-z0-9._-]+", "-", name) + "-verify"))
    path = os.path.abspath(path)
    if os.path.isdir(path) and os.listdir(path):
        have = _git(path, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
        if have != branch:
            raise MilestoneError(f"{path}: exists and is not a checkout of {branch} "
                                 f"(HEAD {have or 'detached/none'})")
        dirty = _git(path, "status", "--porcelain", "--untracked-files=no").stdout.strip()
        before = _git(path, "rev-parse", "HEAD").stdout.strip()
        if dirty and before != head:
            raise MilestoneError(f"{path}: tracked changes in the verify checkout; "
                                 f"not moved to {head[:12]}:\n{_tail(dirty, 10)}")
        if before != head:
            _git(path, "reset", "--quiet", "--hard", head)
        created = False
    else:
        exists = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
                      check=False).returncode == 0
        if exists:
            _git(repo, "branch", "--force", branch, head)
        path = _checkout(repo, path, branch, purpose="integration",
                         start="" if exists else head, named=named)
        before, created = "", True
    now = _git(path, "rev-parse", "HEAD").stdout.strip()
    return {"worktree": path, "branch": branch, "head": now, "moved": before != now,
            "created": created}


def play_check_command(command: str, items: List[dict]) -> str:
    """``command`` with :data:`EXEC_PLACEHOLDER` replaced by one
    `` --exec "<command>"`` per open ``dump:`` item (none: the placeholder
    goes away). A command without the placeholder runs as written."""
    if EXEC_PLACEHOLDER not in command:
        return command
    cmds = list(dict.fromkeys(i["arg"] for i in items if i["kind"] == "dump" and i.get("arg")))
    execs = "".join(' --exec "' + c.replace('"', '\\"') + '"' for c in cmds)
    return command.replace(EXEC_PLACEHOLDER, execs.strip())


def read_play_check(text: str) -> dict:
    """The result JSON of one play check from the command's output: the
    whole text when it parses, else the last line-start ``{`` from which the
    rest parses (a command that logs before its JSON). Nothing readable is a
    synthetic ``error`` result, so the items stay open."""
    raw = str(text or "").strip()
    starts = [0] + [m.start() + 1 for m in re.finditer(r"\n\{", raw)]
    for at in sorted(set(starts)):
        try:
            got = json.loads(raw[at:])
        except ValueError:
            continue
        if isinstance(got, dict):
            return got
    return {"schema": 1, "ok": False, "status": "error", "head": None, "tests": [],
            "dumps": [], "error": "no result JSON in the play check's output: "
                                  + (_tail(raw, 5) or "(empty)")}


def run_play_check(board, name: str, *, worktree: str, out: str,
                   timeout: int = 4 * 3600) -> dict:
    """Run the epic's ``play_check_command`` in the verifier's checkout
    ``worktree`` (:func:`play_check_command` fills ``{exec}`` from the open
    dump items) and write its result JSON to ``out`` (:func:`read_play_check`:
    output with no result JSON is an ``error`` result). No command is
    ``not-run``: nothing runs, nothing is written. The board is not written
    here -- ``verify judge`` reads ``out``."""
    epic = find_epic(board, name)["id"]
    command = str(planner_of(board, epic).get("play_check_command") or "").strip()
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    if not command:
        return {"result": "not-run", "head": head,
                "why": "the epic records no play_check_command: the items stay open"}
    cmd = play_check_command(command, verify_items(board, name))
    proc = _run_test(cmd, worktree, timeout)
    result = read_play_check(proc.stdout or "")
    if proc.returncode not in (0, 1, 2, 3) and result.get("status") in PLAY_CHECK_DECIDED:
        result = {**result, "status": "error",
                  "error": f"exit {proc.returncode} with status {result.get('status')}"}
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    return {"result": "ran", "command": cmd, "exit": proc.returncode, "head": head,
            "status": result.get("status"), "out": os.path.abspath(out),
            **({"stderr": _tail(proc.stderr or "", 20)} if proc.returncode else {})}


def _same_head(a, b) -> bool:
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    return bool(a and b and _HEAD.match(a) and _HEAD.match(b)) and _same_commit(a, b)


def judge_play_check(items: List[dict], result: dict, *, head: str) -> dict:
    """Read one play-check result (schema 1, unreal-setup-dtk) against the
    open verify ``items`` for the integration HEAD ``head``. Pure: writes
    nothing.

    Each item comes out as one of :data:`JUDGE_VERDICTS`:

    * ``automation:<test>`` -- the ``tests[]`` row whose ``name`` is exactly
      ``<test>`` decides: ``passed`` / ``failed``; ``skipped``, no row, or two
      rows that disagree is ``missing``.
    * ``dump:<command>`` -- the ``dumps[]`` row whose ``command`` is exactly
      ``<command>`` is ``judge`` (the verifier reads its output; a dump shows
      static values only, never the runtime of the test run); none is
      ``missing``.
    * ``visual`` -- always ``visual`` (a screenshot card, outside the play
      check).

    The whole result confirms nothing -- every automation and dump item
    ``missing``, with ``unconfirmed`` saying why -- when its ``head`` is not
    ``head`` or its ``status`` is one of :data:`PLAY_CHECK_UNCONFIRMED` (a
    ``timeout`` result's finished tests are kept as ``partial`` evidence
    only). ``build_mismatch`` is set on ``build_failed``: the engine build
    passed at that HEAD and the play check's own editor build did not, so the
    two build different targets -- the scheduler reports it apart."""
    head = str(head or "").strip().lower()
    status = str(result.get("status") or "")
    rhead = str(result.get("head") or "")
    why = ""
    if not _same_head(rhead, head):
        why = f"result head {rhead or '(none)'} is not the target HEAD {head}"
    elif status not in PLAY_CHECK_DECIDED:
        detail = str(result.get("error") or "").strip()
        why = (f"status {status or '(none)'}" + (f": {detail}" if detail else "")
               + ("" if status in PLAY_CHECK_UNCONFIRMED else " (not a known status)"))
    tests: Dict[str, List[dict]] = {}
    for t in result.get("tests") or []:
        if isinstance(t, dict) and isinstance(t.get("name"), str):
            tests.setdefault(t["name"], []).append(t)
    dumps: Dict[str, dict] = {}
    for d in result.get("dumps") or []:
        if isinstance(d, dict) and isinstance(d.get("command"), str):
            dumps.setdefault(d["command"], d)
    out: List[dict] = []
    for item in items:
        row = {"id": item["id"], "scope": item.get("scope", ""), "what": item.get("what", ""),
               "method": item.get("method") or verify_method(item), "kind": item["kind"],
               "failures": int(item.get("failures") or 0)}
        if item["kind"] == "visual":
            out.append({**row, "verdict": "visual", "why": "a person checks the screen"})
            continue
        if item["kind"] == "dump":
            d = dumps.get(item["arg"])
            if why:
                out.append({**row, "verdict": "missing", "why": why})
            elif d is None:
                out.append({**row, "verdict": "missing",
                            "why": f"no dumps[] row for command {item['arg']!r}"})
            else:
                out.append({**row, "verdict": "judge", "output": str(d.get("output") or ""),
                            "why": "read the dump output: static values only"})
            continue
        rows = tests.get(item["arg"], [])
        results = {str(r.get("result") or "") for r in rows}
        if why:
            partial = [f"{r.get('name')}: {r.get('result')}" for r in rows]
            out.append({**row, "verdict": "missing", "why": why,
                        **({"partial": partial} if partial else {})})
        elif not rows:
            out.append({**row, "verdict": "missing",
                        "why": f"no tests[] row named exactly {item['arg']!r}"})
        elif len(results) > 1:
            out.append({**row, "verdict": "missing",
                        "why": f"{len(rows)} tests[] rows named {item['arg']!r} disagree: "
                               + ", ".join(sorted(results))})
        elif results <= {"passed", "failed"}:
            r = rows[0]
            verdict = r["result"]
            evidence = (f"play-check {status} @ {head}: {r['name']} {verdict}"
                        + (f" ({r.get('seconds')}s)" if r.get("seconds") is not None else "")
                        + (f"\n- detail: {r.get('detail')}" if r.get("detail") else "")
                        + (f"\n- log: {r.get('log')}" if r.get("log") else "")
                        + (f"\n- report: {result.get('report_dir')}"
                           if result.get("report_dir") else ""))
            out.append({**row, "verdict": verdict, "evidence": evidence,
                        "why": f"tests[] row {r['name']!r} {verdict}"})
        else:
            out.append({**row, "verdict": "missing",
                        "why": f"tests[] row {item['arg']!r} is {', '.join(sorted(results))}"})
    counts = {v: sum(1 for r in out if r["verdict"] == v) for v in JUDGE_VERDICTS}
    return {"head": head, "result_head": rhead, "status": status,
            "unconfirmed": why, "build_mismatch": status == "build_failed",
            "items": out, "counts": counts}


def play_check_line(judged: dict) -> str:
    """The ``PLAY CHECK RUN`` epic comment of one judged result."""
    c = judged["counts"]
    lines = [f"{PLAY_CHECK_RUN} @ {judged['head']}: {judged['status'] or '(no status)'} -- "
             + ", ".join(f"{k} {c[k]}" for k in JUDGE_VERDICTS)]
    if judged["unconfirmed"]:
        lines.append(f"- unconfirmed: {judged['unconfirmed']} (모든 automation·dump 항목은 "
                     "미확인으로 남는다)")
    if judged["build_mismatch"]:
        lines.append(f"- build mismatch: {ENGINE_BUILD} passed 인 HEAD 에서 play-check 의 "
                     "에디터 빌드가 실패했다 -- 두 빌드의 대상이 다르다")
    for r in judged["items"]:
        if r["verdict"] in ("missing", "failed"):
            lines.append(f"- {r['verdict']}: {r['id']} ({r['method']}): {r['why']}")
    return "\n".join(lines)


def judge_and_record(board, name: str, result: dict, *, head: str, post: bool = False,
                     record: bool = False, by: str = "") -> dict:
    """:func:`judge_play_check` over the milestone's open items; ``record``
    writes each ``passed`` / ``failed`` automation verdict through
    :func:`record_verify` (one that the board refuses is reported in
    ``errors``, the rest still go) and implies ``post``, which leaves the
    :func:`play_check_line` comment on the epic. ``missing``, ``judge`` and
    ``visual`` items are never recorded here."""
    items = verify_items(board, name)
    judged = judge_play_check(items, result, head=head)
    recorded, errors = [], []
    if record:
        for r in judged["items"]:
            if r["verdict"] not in VERIFY_RESULTS:
                continue
            try:
                got = record_verify(board, name, r["id"], r["verdict"], head=head,
                                    evidence=r["evidence"], by=by)
                recorded.append({"item": r["id"], "result": r["verdict"],
                                 "repeat": got.get("repeat", False),
                                 **({"followup": got["followup"]} if got.get("followup")
                                    else {})})
            except MilestoneError as exc:
                errors.append({"item": r["id"], "error": str(exc)})
    if record or post:
        board.comment(find_epic(board, name)["id"], play_check_line(judged))
    return {**judged, "recorded": recorded, "errors": errors, "posted": bool(record or post)}


def verify_next(board, name: str, *, fail_limit: int, head: str = "",
                sent: str = "") -> dict:
    """Where the scheduler goes after the verifier's report (claunch-hj97k.3),
    read from the board: ``ask`` when an open item has failed ``fail_limit``
    times or more (a PLAY FAILED never counts toward the defer limit, so the
    same failure would go round without a person); else ``dispatch`` when an
    open item has a follow-up scope still open (its ``play-of`` scope is work
    to dispatch, and the check runs again after it lands); else ``confirm``
    (what is left -- missing, dump, visual, a failure whose follow-up is
    closed -- goes on the confirm request). Given both ``head`` (the HEAD of
    the VERIFIED line that came back) and ``sent`` (the HEAD the scheduler
    asked for), a reply about another HEAD is ``stale``: next is ``wait``
    and nothing else is read -- that line goes in the summary and the
    scheduler keeps waiting for its own. Reads only."""
    if int(fail_limit) < 1:
        raise MilestoneError(f"--fail-limit {fail_limit}: 1 or more")
    if str(head or "").strip() and str(sent or "").strip() \
            and not _same_commit(head, sent):
        return {"next": "wait", "stale": True, "head": head.strip(), "sent": sent.strip()}
    items = verify_items(board, name)
    failed = [i for i in items if i["state"] == "failed"]
    over = [i["id"] for i in failed if int(i.get("failures") or 0) >= int(fail_limit)]
    pending = [i["id"] for i in failed
               if any(_still_open(board, f) for f in _followups_of(board, name, i))]
    nxt = "ask" if over else "dispatch" if pending else "confirm"
    return {"next": nxt, "stale": False, "open": len(items),
            "failed": [i["id"] for i in failed],
            "over_limit": over, "followup_open": pending,
            "kinds": {k: sum(1 for i in items if i["kind"] == k) for k in VERIFY_KINDS}}


def _followups_of(board, name: str, item: dict) -> List[str]:
    """The follow-up scopes of a failed item: the ones its PLAY FAILED lines
    name and the ones labelled ``play-of:<item>`` (a follow-up whose PLAY
    FAILED line was never written)."""
    epic = find_epic(board, name)["id"]
    labelled = [r["id"] for r in children(board, name, epic)
                if f"{LABEL_PLAY_OF}{item['id']}" in _labels(r)]
    return list(dict.fromkeys(list(item.get("followups") or []) + labelled))


# --------------------------------------------------------------------------- #
# after integration: engine build, landing on master, the freeze (claunch-mrfkg)
# --------------------------------------------------------------------------- #

#: How the integration branch reaches master (claunch-mrfkg, gds6-4e7m
#: CONTRACT v1): ``local`` merges it into the base branch here, ``--no-ff``,
#: and pushes nothing; ``pr`` pushes it and opens a pull request a person
#: merges. The value is the epic's ``planner.landing``; missing or anything
#: else reads as :data:`DEFAULT_LANDING`.
LANDING_MODES = ("local", "pr")
DEFAULT_LANDING = "local"
#: Epic comment that fixes the landing mode of a batch when it starts
#: (``claunch milestone worktree``): a batch keeps the mode it started with,
#: and a changed epic value applies from the next batch.
LANDING_MODE = "LANDING MODE"
ENGINE_BUILD = "ENGINE BUILD"
MILESTONE_PR = "MILESTONE PR"
MILESTONE_PR_CLOSED = "MILESTONE PR CLOSED"
#: The master-side commit, on each merged scope and on the epic (gds6-szil.24.14.8
#: CONTRACT: first line, then ``- master: <sha>`` and ``- merge: <sha>``).
ON_MASTER = "MILESTONE ON MASTER"
FROZEN = "MILESTONE FROZEN"
FREEZE_REFUSED = "MILESTONE FREEZE REFUSED"
#: The build kinds a failed engine build is reported as (mrfkg SCOPE ADD b).
#: ``environment`` is a shortage of the machine, not of the scope's code.
BUILD_KINDS = ("compile", "environment")
#: Output that names a shortage of the build machine (memory, paging file):
#: Windows error 1455, MSVC C3859 / C1076 / C1060, a plain out of memory.
ENVIRONMENT_SHORTAGE = re.compile(
    r"\bC3859\b|\bC1076\b|\bC1060\b|(?<![\w.])\(1455\)|(?:error|code)\s*[:=]?\s*1455\b"
    r"|ERROR_COMMITMENT_LIMIT|paging file is too small|out of (?:virtual )?memory"
    r"|out of heap space", re.I)
_MERGE_LINE = re.compile(r"^- merge: ([0-9a-f]{40})\s*$", re.M)
_PR_LINE = re.compile(rf"^{MILESTONE_PR}: (\S+) @ ([0-9a-f]{{40}})")
#: Identity for the merge commits this module makes (also used by integrate).
_IDENT = ("-c", "user.name=claunch milestone", "-c", "user.email=milestone@claunch.invalid")


def landing_mode(board, epic: str, planner: dict) -> dict:
    """``{mode, source}``: the batch's mode. The first ``LANDING MODE`` comment
    on the epic wins (the batch started with it); before that, the epic's
    ``planner.landing``; an epic with no value -- or another word -- is
    ``local``."""
    for text in _comments(board, epic):
        if text.startswith(f"{LANDING_MODE}:"):
            words = text.split(":", 1)[1].split()
            if words and words[0] in LANDING_MODES:
                mode = words[0]
                return {"mode": mode, "source": "batch"}
    value = str(planner.get("landing") or "").strip()
    if value in LANDING_MODES:
        return {"mode": value, "source": "planner"}
    return {"mode": DEFAULT_LANDING,
            "source": "default" if not value else f"default ({value!r} is not "
                                                   f"one of {', '.join(LANDING_MODES)})"}


def fix_landing_mode(board, name: str) -> dict:
    """Record the batch's landing mode on the epic once (``LANDING MODE:
    <mode>``), so a later edit of the epic's value does not change a batch
    already under way. Answers ``{mode, source, recorded}``."""
    epic = find_epic(board, name)["id"]
    planner = planner_of(board, epic)
    got = landing_mode(board, epic, planner)
    if got["source"] == "batch":
        return {**got, "recorded": False}
    board.comment(epic, f"{LANDING_MODE}: {got['mode']} (from {got['source']}). "
                        "이 묶음은 이 모드로 끝난다; 에픽 값을 바꾸면 다음 묶음부터 적용된다.")
    return {**got, "recorded": True}


def _remote(planner: dict) -> str:
    return str(planner.get("remote") or "origin")


def base_master(planner: dict, mode: str, *, fetch: bool = True) -> dict:
    """The master the landing and the start-point calculation read, by mode
    (mrfkg SCOPE REVISED 5): ``local`` is the repo's ``refs/heads/<base>``;
    ``pr`` is ``refs/remotes/<remote>/<base>`` after a fetch of that branch.
    Answers ``{mode, ref, sha}``."""
    repo, base = str(planner.get("repo") or ""), str(planner.get("base_branch") or "")
    if not (repo and base):
        raise MilestoneError("planner: repo and base_branch are required")
    if mode == "pr":
        remote = _remote(planner)
        if fetch:
            _git(repo, "fetch", "--quiet", remote, base)
        ref = f"refs/remotes/{remote}/{base}"
    elif mode == "local":
        ref = f"refs/heads/{base}"
    else:
        raise MilestoneError(f"landing mode {mode!r}: one of {', '.join(LANDING_MODES)}")
    sha = _git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip()
    if not sha:
        raise MilestoneError(f"{repo}: no {ref}")
    return {"mode": mode, "ref": ref, "sha": sha}


def classify_build(output: str) -> str:
    """``environment`` when the output names a machine shortage, else ``compile``."""
    return "environment" if ENVIRONMENT_SHORTAGE.search(output or "") else "compile"


def _build_records(board, epic: str, head: str) -> List[str]:
    return [t for t in _comments(board, epic)
            if t.startswith(ENGINE_BUILD) and f"@ {head}" in t.splitlines()[0]]


def build(board, name: str, *, worktree: str, timeout: int = 4 * 3600) -> dict:
    """The engine build of the integration HEAD (mrfkg SCOPE ADD a-c).

    The command is the epic's ``planner.build_command`` -- it is meant to call
    the build server, never a build of this machine's own. No command: the
    build is not run, nothing is written (``result: not-run``). Otherwise
    the result goes on the epic as ``ENGINE BUILD passed @ <head>`` or
    ``ENGINE BUILD FAILED (<kind>) @ <head>``; ``kind`` is ``environment``
    for a shortage of the build machine, which is not a scope failure, and
    ``compile`` otherwise. Nothing here frees memory -- no WSL shutdown, no
    daemon stop."""
    epic = find_epic(board, name)["id"]
    planner = planner_of(board, epic)
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    cmd = str(planner.get("build_command") or "").strip()
    if not cmd:
        return {"result": "not-run", "head": head,
                "why": "the epic records no build_command"}
    proc = _run_test(cmd, worktree, timeout)
    if proc.returncode == 0:
        board.comment(epic, f"{ENGINE_BUILD} passed @ {head}")
        return {"result": "passed", "head": head}
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    kind = classify_build(out)
    board.comment(epic, f"{ENGINE_BUILD} FAILED ({kind}) @ {head}: `{cmd}` exit "
                        f"{proc.returncode}\n" + _tail(out)
                  + ("\n환경 부족(메모리 등)이다 — 범위 실패로 세지 않는다. 빌드 서버의 "
                     "자원이 돌아오면 다시 부른다." if kind == "environment" else ""))
    return {"result": "failed", "kind": kind, "head": head, "exit": proc.returncode,
            "tail": _tail(out)}


def build_line(board, name: str, head: str) -> str:
    """The ``- build: ...`` line of the check request, or a refusal when the
    epic records a build command and the build at ``head`` failed or has not
    run (a failed build does not ask for the play check)."""
    epic = find_epic(board, name)["id"]
    cmd = str(planner_of(board, epic).get("build_command") or "").strip()
    if not cmd:
        return "- build: build not run (the epic records no build_command)"
    if not head:
        raise MilestoneError("the epic records a build_command: confirm needs --head "
                             "(the integration HEAD the build ran on)")
    recs = _build_records(board, epic, head)
    if not recs:
        raise MilestoneError(f"no engine build recorded @ {head}: run "
                             f"'claunch milestone build --spec {name}' first")
    last = recs[-1].splitlines()[0]
    if " FAILED " in f" {last} ":
        raise MilestoneError(f"the engine build failed @ {head} ({last}): the play "
                             "check is not requested")
    return f"- build: passed @ {head}"


#: How many open items the ``- play:`` line names before ``외 n개``; the
#: ``play`` object carries them all.
PLAY_LINE_ITEMS = 3
PLAY_STATES = ("open", "passed", "not-run")


def play_summary(board, name: str) -> dict:
    """The verify items of milestone ``name`` as the confirm request reads
    them (claunch-hj97k.2, user decision th-636741 [27]: warn, never refuse).
    Fixed keys, for a person and for the scheduler alike:

    ``state`` -- ``open`` while any item is open or failed (a waived item is
    not counted), else ``passed`` when some item passed its play check, else
    ``not-run`` (no item, or every item waived); ``open`` -- the open count;
    ``items`` -- every open item (``id``, ``scope``, ``what``, ``method``,
    ``state``); ``scopes`` -- the scopes of those items, in order; ``heads``
    -- the integration HEADs the passed items were checked on, in order;
    ``line`` -- the ``- play:`` line made from the rest (:func:`play_line`)."""
    items = verify_items(board, name, everything=True)
    open_ = [i for i in items if i["open"]]
    heads: List[str] = []
    for i in items:
        if i["state"] == "verified" and i["head"] and i["head"] not in heads:
            heads.append(i["head"])
    scopes: List[str] = []
    for i in open_:
        if i["scope"] not in scopes:
            scopes.append(i["scope"])
    out = {"state": "open" if open_ else ("passed" if heads else "not-run"),
           "open": len(open_),
           "items": [{"id": i["id"], "scope": i["scope"],
                      "what": " ".join(str(i["what"]).split()),
                      "method": i["method"], "state": i["state"]} for i in open_],
           "scopes": scopes, "heads": heads}
    out["line"] = play_line(out)
    return out


def play_line(play: dict) -> str:
    """The ``- play:`` line of the check request, made from a
    :func:`play_summary` object: ``- play: open <n> (<scopes>) <items>`` --
    the first :data:`PLAY_LINE_ITEMS` items, then ``외 <k>개`` --,
    ``- play: passed @ <heads>`` or ``- play: not-run``."""
    if play["state"] == "open":
        shown = [f"{i['id']} {i['what']} [{i['method']}]"
                 + (" (failed)" if i["state"] == "failed" else "")
                 for i in play["items"][:PLAY_LINE_ITEMS]]
        rest = len(play["items"]) - len(shown)
        if rest > 0:
            shown.append(f"외 {rest}개")
        return (f"- play: open {play['open']} ({', '.join(play['scopes'])}) "
                + "; ".join(shown))
    if play["state"] == "passed":
        return f"- play: passed @ {', '.join(play['heads'])}"
    return "- play: not-run"


def _play_state(line: str) -> str:
    """The state word of a recorded ``- play:`` value; ``""`` when the
    request carries none (one made before claunch-hj97k.2)."""
    word = str(line or "").split(" ", 1)[0]
    return word if word in PLAY_STATES else ""


def _merged_scopes(board, name: str) -> List[dict]:
    """``[{scope, merge}]`` for every closed scope with a ``MILESTONE MERGED``
    record (its last ``- merge:`` line)."""
    board = _snapshot(board)
    epic = find_epic(board, name)["id"]
    closed = [r for r in children(board, name, epic)
              if is_scope(r) and r.get("status") == "closed"]
    _prefetch(board, [r["id"] for r in closed])
    out = []
    for r in closed:
        merges = [m for t in _comments(board, r["id"]) if t.startswith(MERGED)
                  for m in _MERGE_LINE.findall(t)]
        if merges:
            out.append({"scope": r["id"], "merge": merges[-1]})
    return out


def _holder(repo: str, branch: str) -> Optional[str]:
    """The worktree that has ``branch`` checked out, if any."""
    path = None
    for line in _git(repo, "worktree", "list", "--porcelain").stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


def _move_branch(repo: str, branch: str, old: str, new: str, *, how: str) -> None:
    """Move ``branch`` from ``old`` to ``new``: in the worktree that has it
    checked out (it must be clean) with ``git merge --ff-only``, else by a
    compare-and-swap ``update-ref``."""
    holder = _holder(repo, branch)
    if holder:
        if _git(holder, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise MilestoneError(f"{holder}: {branch} is checked out there with "
                                 f"uncommitted changes; {how} not done")
        if _git(holder, "rev-parse", "HEAD").stdout.strip() != old:
            raise MilestoneError(f"{holder}: {branch} moved meanwhile; {how} not done")
        _git(holder, "merge", "--ff-only", "--quiet", new)
    else:
        _git(repo, "update-ref", f"refs/heads/{branch}", new, old)


def _land_local(planner: dict, head: str, *, name: str, scratch: Optional[str]) -> dict:
    repo, base = str(planner.get("repo")), str(planner.get("base_branch"))
    old = base_master(planner, "local")["sha"]
    if _git(repo, "merge-base", "--is-ancestor", head, old, check=False).returncode == 0:
        master = old  # landed before (a rerun after the board write failed)
    else:
        tmp, _ = _temp_path(repo, "l")
        try:
            _temp_checkout(repo, tmp, old, plain=True)  # a merge: git alone reads it
            merge = _git(tmp, *_IDENT, "merge", "--no-ff", "--no-edit", "-m",
                         f"milestone {name}: land {planner.get('integration_branch')} "
                         f"({head[:12]})", head, check=False)
            if merge.returncode != 0:
                raise MilestoneError(f"merging {head[:12]} into {base} @ {old[:12]} "
                                     "conflicts; nothing was changed\n"
                                     + _tail(merge.stdout + merge.stderr))
            master = _git(tmp, "rev-parse", "HEAD").stdout.strip()
        finally:
            _drop_checkout(repo, tmp)
        _move_branch(repo, base, old, master, how="the local landing")
    remote_ref = f"refs/remotes/{_remote(planner)}/{base}"
    pending = None
    if _git(repo, "rev-parse", "--verify", "--quiet", remote_ref, check=False).returncode == 0:
        pending = int(_git(repo, "rev-list", "--count", f"{remote_ref}..{master}")
                      .stdout.strip() or 0)
    return {"master": master, "push_pending": pending}


class GhForge:
    """Pull requests through ``gh``, run in the planner's repo. Tests pass a
    fake with the same two methods."""

    def __init__(self, repo: str):
        self.repo = repo

    def _gh(self, *args: str) -> str:
        proc = subprocess.run(["gh", *args], cwd=self.repo, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode != 0:
            raise MilestoneError(f"gh {' '.join(args[:2])}: "
                                 f"{(proc.stderr or proc.stdout).strip()}")
        return proc.stdout

    def create(self, *, base: str, head: str, title: str, body: str) -> str:
        """Open the PR; answers its URL."""
        return self._gh("pr", "create", "--base", base, "--head", head,
                        "--title", title, "--body", body).strip().splitlines()[-1]

    def view(self, url: str) -> dict:
        """``{state: OPEN|CLOSED|MERGED, merge_commit: <sha or ''>}``."""
        data = json.loads(self._gh("pr", "view", url, "--json", "state,mergeCommit"))
        return {"state": str(data.get("state") or ""),
                "merge_commit": str((data.get("mergeCommit") or {}).get("oid") or "")}


def _last_pr(board, epic: str) -> Optional[dict]:
    pr = None
    for text in _comments(board, epic):
        m = _PR_LINE.match(text)
        if m:
            pr = {"url": m.group(1), "head": m.group(2), "closed": False}
        elif pr and text.startswith(f"{MILESTONE_PR_CLOSED}: {pr['url']}"):
            pr["closed"] = True
    return pr


def _on_master(board, epic: str) -> Optional[str]:
    for text in reversed(_comments(board, epic)):
        if text.startswith(ON_MASTER):
            m = re.search(r"^- master: ([0-9a-f]{40})", text, re.M)
            if m:
                return m.group(1)
    return None


def record_on_master(board, name: str, master: str, *, mode: str, head: str,
                     extra: str = "") -> List[str]:
    """``MILESTONE ON MASTER`` on every merged scope (``- master:`` and
    ``- merge:``, gds6-szil.24.14.8 CONTRACT) and once on the epic."""
    epic = find_epic(board, name)["id"]
    done = []
    for row in _merged_scopes(board, name):
        board.comment(row["scope"], f"{ON_MASTER}\n- master: {master}\n"
                                    f"- merge: {row['merge']}\n- mode: {mode}")
        done.append(row["scope"])
    board.comment(epic, f"{ON_MASTER}\n- master: {master}\n- mode: {mode}\n"
                        f"- integration head: {head}\n- scopes: {', '.join(done) or '-'}"
                  + (f"\n{extra}" if extra else ""))
    return done


def land(board, name: str, *, worktree: str, forge=None, scratch: Optional[str] = None,
         new_pr: bool = False, ledger=None) -> dict:
    """Bring the integrated milestone to master by the batch's landing mode.

    Runs only when every scope is closed and a person's approval
    (``CONFIRM APPROVED``, :func:`approve_check`) names the integration
    HEAD there now -- and, in local mode, the master HEAD there now. Closing
    the check by hand approves nothing (claunch-f92qg). ``result``:

    - ``held``: a scope is open, no approval is recorded (``why`` says so,
      also for a check closed with no approval), or the approval is for
      other HEADs (``stale``); nothing written.
    - ``failed``: the merge was refused (a conflict, a moved or dirty base);
      ``CONFIRM LAND FAILED <approval>: <why>`` is on the check, which stays
      open. Calling again retries under the same approval.
    - ``landed``: master holds it; ``MILESTONE ON MASTER`` is on every merged
      scope and the epic. Local: the integration HEAD merged ``--no-ff`` into
      the base branch, nothing pushed (``push_pending`` counts what the remote
      lacks). PR: the PR's merge commit -- for a squash merge, the squash
      commit -- with local base fast-forwarded to the remote's when it can be.
    - ``pr-open``: the PR is opened (first call) or not merged yet.
    - ``pr-closed``: closed without merging. The scheduler tells the user;
      nothing is discarded. ``new_pr`` opens a fresh one after that.

    Calling it again after ``landed`` changes nothing: the merge runs once
    per approval."""
    epic = find_epic(board, name)["id"]
    planner = planner_of(board, epic)
    mode = landing_mode(board, epic, planner)["mode"]
    already = _on_master(board, epic)
    if already:
        return {"result": "landed", "mode": mode, "master": already, "again": True}
    st = state(board, name)
    if st["next"] not in ("confirm", "done"):
        return {"result": "held", "mode": mode,
                "why": f"the milestone is {st['next']!r}: scopes are open"}
    check = st["check"]
    rec = _seal(_check_records(_comments(board, check)), check, ledger) if check else None
    approval = rec["approvals"][-1] if rec and rec["approvals"] else None
    if approval is None:
        closed = st["check_status"] == "closed"
        why = (f"승인 기록 없음: the play check {check} was closed without an approval "
               "record — closing it does not approve landing; " + APPROVE_WHERE if closed
               else f"승인 기록 없음: the play check {check} waits for a person's approval "
                    "on the Fleet card — " + APPROVE_WHERE)
        unsealed = rec["unsealed"] if rec else []
        if unsealed:
            path = approval_ledger() if ledger is None else ledger
            why += (f"; 장부에 없는 CONFIRM APPROVED 코멘트 {len(unsealed)}건은 승인으로 보지 "
                    f"않는다 — 이 머신의 장부 {path} 에 승인 {unsealed[-1]['id']} 가 없다 "
                    "(승인은 Fleet 창을 띄운 데몬의 장부에 있다; 다른 머신의 land 는 그 장부를 "
                    "보지 못한다)")
        return {"result": "held", "mode": mode, "unapproved": True,
                "unsealed": [a["id"] for a in unsealed], "why": why}
    if approval["id"] in rec["landed"]:
        return {"result": "landed", "mode": mode, "master": rec["landed"][approval["id"]],
                "again": True, "approval": approval["id"]}
    branch = str(planner.get("integration_branch") or "")
    have = _git(worktree, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
    if have != branch:
        raise MilestoneError(f"{worktree}: HEAD is {have or 'detached'}, not {branch}")
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    master_now = base_master(planner, "local")["sha"] if mode == "local" else ""
    moved = [w for w, a, b in (("integration HEAD", approval["integration_head"], head),
                               ("master HEAD", approval["master_head"], master_now))
             if b and a != b]
    if moved:
        return {"result": "held", "mode": mode, "stale": True, "approval": approval["id"],
                "head": head, "master": master_now or None,
                "why": f"the approval {approval['id']} was given at other HEADs "
                       f"({', '.join(moved)} moved): 다시 확인해 주세요"}
    aid = approval["id"]
    if mode == "local":
        try:
            out = _land_local(planner, head, name=name, scratch=scratch)
        except MilestoneError as exc:
            board.comment(check, f"{CONFIRM_LAND_FAILED} {aid}: {_tail(str(exc), 8)}")
            return {"result": "failed", "mode": mode, "approval": aid, "head": head,
                    "why": str(exc)}
        pend = out["push_pending"]
        line = ("- push pending: no remote ref" if pend is None
                else f"- push pending: {pend} commits")
        scopes = record_on_master(board, name, out["master"], mode=mode, head=head,
                                  extra=line)
        _close_check(board, check, aid, out["master"])
        return {"result": "landed", "mode": mode, "master": out["master"], "head": head,
                "push_pending": pend, "scopes": scopes, "approval": aid}
    forge = forge or GhForge(str(planner.get("repo")))
    base, remote = str(planner.get("base_branch")), _remote(planner)
    pr = _last_pr(board, epic)
    if pr is None or (pr["closed"] and new_pr):
        # claunch-r1mxf: the pre-push hook skips objects of commits a
        # remote-tracking ref reaches, so name them (and fail before the ref)
        try:
            lfs_push.ensure_objects(worktree, remote, head,
                                    base_refs=(f"refs/remotes/{remote}/{branch}",
                                               f"refs/remotes/{remote}/{base}"))
        except lfs_push.LfsPushError as exc:
            raise MilestoneError(f"land {branch}: {exc}") from None
        _git(worktree, "push", "--quiet", remote, f"{head}:refs/heads/{branch}")
        url = forge.create(base=base, head=branch, title=f"milestone {name}: {branch}",
                           body=f"Milestone {name} ({epic}), integration HEAD {head}.\n"
                                "Merged scopes carry MILESTONE MERGED on the board.")
        board.comment(epic, f"{MILESTONE_PR}: {url} @ {head}")
        return {"result": "pr-open", "mode": mode, "url": url, "head": head, "opened": True}
    if pr["closed"]:
        return {"result": "pr-closed", "mode": mode, "url": pr["url"], "head": pr["head"]}
    seen = forge.view(pr["url"])
    if seen["state"] == "MERGED" and seen["merge_commit"]:
        master = seen["merge_commit"]
        remote_master = base_master(planner, "pr")["sha"]
        repo = str(planner.get("repo"))
        local = _git(repo, "rev-parse", f"refs/heads/{base}").stdout.strip()
        if _git(repo, "merge-base", "--is-ancestor", local, remote_master,
                check=False).returncode == 0:
            if local != remote_master:
                _move_branch(repo, base, local, remote_master, how="the fast-forward")
            local_line = f"- local {base}: {remote_master}"
        else:
            local_line = (f"- local {base}: {local} has commits the remote lacks; not "
                          "moved (a person reconciles it)")
        scopes = record_on_master(board, name, master, mode=mode, head=pr["head"],
                                  extra=f"- pr: {pr['url']}\n{local_line}")
        _close_check(board, check, aid, master)
        return {"result": "landed", "mode": mode, "master": master, "url": pr["url"],
                "head": pr["head"], "scopes": scopes, "approval": aid}
    if seen["state"] == "CLOSED":
        board.comment(epic, f"{MILESTONE_PR_CLOSED}: {pr['url']} (not merged). 원장은 "
                            "자동으로 버리지 않는다 — 버리는 것은 사람의 일이다. 새 PR 은 "
                            "claunch milestone land --new-pr.")
        return {"result": "pr-closed", "mode": mode, "url": pr["url"], "head": pr["head"]}
    return {"result": "pr-open", "mode": mode, "url": pr["url"], "head": pr["head"]}


def _close_check(board, check: str, aid: str, master: str) -> None:
    """The completion write: ``CONFIRM LANDED <approval> <master>`` on the
    check, then the check closed (unless a person closed it already)."""
    board.comment(check, f"{CONFIRM_LANDED} {aid} {master}")
    row = board.show(check)
    if row.get("status") != "closed":
        # A person may have taken the check: bd refuses the scheduler's close
        # of an assigned issue (claunch-bcbtp).
        _close_unassigned(board, check, f"landed {master} (approval {aid})",
                          assignee=str(row.get("assignee") or ""))


def _post(url: str, body: dict, timeout: float, *, session: str = ""):
    """POST ``body`` to the planner, its headers from the one gds6 header
    gateway (:func:`planner_http.prepare`: the machine token, and the session
    header when ``session`` names the calling session, claunch-px83d)."""
    from . import planner_http
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode("utf-8"),
                                 headers={"content-type": "application/json",
                                          "accept": "application/json"})
    planner_http.prepare(req, session=session)
    context, _skipped = tls.context_for(url)  # logs a skipped verification
    return urllib.request.urlopen(req, timeout=timeout,  # noqa: S310 -- http(s), checked
                                  context=context)


def freeze(board, name: str, *, by: str, poster=None, timeout: float = 30.0,
           session: str = "") -> dict:
    """Trigger the planner's one-time freeze of the milestone's results
    (mrfkg CHANGED 2; gds6-4e7m CONTRACT v1): ``POST <server>/w/<workspace>
    /api/rule-ledger/freeze`` with ``{milestone, by}``. Only after
    ``MILESTONE ON MASTER`` is on the epic. ``result``: ``frozen`` (200; the
    call is idempotent, ``already`` lists what was frozen before),
    ``refused`` (an HTTP error with a body, e.g. 409), ``unreachable``."""
    from . import planner_http
    if not str(by or "").strip():
        raise MilestoneError("freeze: --by names who asked (the planner records it)")
    epic = find_epic(board, name)["id"]
    planner = planner_of(board, epic)
    if not _on_master(board, epic):
        raise MilestoneError(f"{epic}: no {ON_MASTER} yet — land the milestone first")
    try:
        url = planner_http._base(str(planner.get("server") or ""),
                                 str(planner.get("workspace") or "")) + "/api/rule-ledger/freeze"
    except ValueError as exc:
        raise MilestoneError(f"planner: {exc}") from exc
    body = {"milestone": str(planner.get("milestone") or ""), "by": by.strip()}
    try:
        send = poster or (lambda u, b, t: _post(u, b, t, session=session))
        with send(url, body, timeout) as res:
            data = json.loads(res.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace") if exc.fp else ""
        board.comment(epic, f"{FREEZE_REFUSED}: HTTP {exc.code} {_tail(text, 5)}")
        return {"result": "refused", "status": exc.code, "body": text}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"result": "unreachable", "why": str(getattr(exc, "reason", exc))}
    frozen, again = list(data.get("frozen") or []), list(data.get("already") or [])
    board.comment(epic, f"{FROZEN}: frozen {len(frozen)}, already {len(again)} (by {by.strip()})")
    return {"result": "frozen", "frozen": frozen, "already": again}
