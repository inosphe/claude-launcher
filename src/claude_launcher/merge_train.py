"""The merge train's store and verdict rules (claunch-ary2g.1.2, shadow mode).

The daemon reads the leader runs' landing queues (``collections.landing``),
orders the unsettled rows by their push ``seq`` (FIFO; a re-push gets a new
``seq`` and so goes to the back -- decision d1, recommended answer), and
measures the first ``k`` of them as one train with ``tools/preview_land.py
--train`` (claunch-ary2g.1.1). Each verdict is written to
``<base_home>/daemon/merge-train.sqlite3`` and nowhere else: nothing here
merges, notifies a worker or changes a leader run. That is the shadow mode of
claunch-ary2g.1 DESIGN §8 step 2; P2/P3 read the same store.

Candidate states (DESIGN §3.2):

``queued``     waiting for a train.
``measuring``  in the train being measured now.
``green``      its prefix passed and every prefix before it passed, on ``base``.
``red``        its prefix failed while the prefix before it passed (the failure
               belongs to this candidate). The first red is measured once more
               (``AUTO_REMEASURE_LIMIT``, the delayed sweep's rule) before it
               sticks.
``conflict``   its prefix could not be built (merge-tree conflict). It stays
               until the tip changes: the leader resolves no conflict (d2,
               recommended answer).
``stale``      it was green or measuring on a base the target has since left;
               measured again on the new base. No worker is told (R2).
``invalid``    the request's tip changed after it was queued (a push after the
               request); measured again from the new tip.

``stale`` and ``invalid`` are waiting states like ``queued``: a train takes
them.

A moved base does not by itself undo a measurement (claunch-ary2g.1.5, user
decision d-cancel). When the checkout's tool can answer ``--advance-to``,
:meth:`Store.reconcile` leaves a running train and its greens alone, and the
clock asks the tool whether the advance reaches what the train reads (the
rule ``merge_ready.py`` applies to a moved preview): no -- the train keeps
running, a green is carried to the new base (``valid_base``); yes or cannot
tell -- the train is stopped and its members are ``stale``, a green is
``stale``. A checkout without that mode keeps the old rule (any move undoes).

One tip is one prefix (claunch-ary2g.1.5): candidates stay one row per issue,
but the rows that share a tip (a PR carrying several issues) are one member
of a train, and its verdict is applied to each of them. Every transition is also appended to ``events``, the record the V3
shadow aggregation reads.

The tool is called across one subprocess boundary (:func:`run_tool`), so the
tests replace it with a fake runner.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

STATES = ("queued", "measuring", "green", "red", "conflict", "stale", "invalid")
#: States a train takes candidates from (besides ``green``, re-measured as part
#: of the prefix in front of a waiting candidate).
WAITING = ("queued", "stale", "invalid")
#: A landing row in one of these is not a candidate (improv-common.yaml
#: ``landing-queue``: settled values).
SETTLED_ROWS = ("landed", "rejected")
#: States whose verdict is already in: :meth:`Store.ready` may step over these
#: to reach a green behind them (claunch-memfz). A train never takes them
#: (:data:`WAITING` does not name them and :meth:`Store.next_members` selects
#: only queued/stale/invalid/green), so no later row's ``tree`` was measured on
#: a prefix that carried them -- merging past them produces the tree the row
#: behind them was measured on. Every other non-green state is a row still
#: waiting for a verdict and stops the walk.
SKIPPED_STATES = ("red", "conflict")

#: How many candidates one train measures, when the daemon's
#: ``merge_train_length`` setting says nothing. One, because a prefix costs the
#: full selection and the tool's hour is easier to outrun with three: on
#: 2026-11-30 a three-prefix train spent its hour and returned no verdict for
#: any of them, while single-candidate trains finished (operator's decision,
#: gds6 session s6451: the measurement of one candidate here runs 35-50 minutes
#: under load, so a bundle of three cannot fit the 3600s tool bound).
DEFAULT_LENGTH = 1
AUTO_REMEASURE_LIMIT = 1
TRAIN_NS = "refs/claunch/train/"
#: The tool's command in the measured checkout; the train arguments follow.
DEFAULT_COMMAND = ("uv", "run", "--no-sync", "python", "tools/preview_land.py")
TOOL_PATH = "tools/preview_land.py"
#: The principal the measuring window grant is requested for.
PRINCIPAL = "merge-train"
#: Seconds the tool may run for one train before it is stopped.
TOOL_TIMEOUT = 3600.0
#: How much of the tool's output a stored copy keeps. The tool prints a section
#: per prefix and its verdict lines at the end, so a failed prefix's name is
#: usually in the head while the verdicts are in the tail: keeping only the tail
#: loses exactly the name a reader needs to know what went red (claunch-o1icw).
#: Both ends are kept with a marker where the middle was cut.
OUTPUT_HEAD = 8000
OUTPUT_TAIL = 12000
#: The receipt file keeps both ends too, in a smaller copy than the database's.
RECEIPT_HEAD = 2000
RECEIPT_TAIL = 2000
#: A failure marker's own line plus this many lines either side is what names
#: the failing test and shows its assertion (pytest's ``FAILED ...::name`` and
#: ``= FAILURES =`` section, node --test's ``✖ name`` and ``failing tests:``).
FAILED_CONTEXT = 2
#: The caps on a receipt's extracted failure lines, so one very broken run does
#: not make the receipt larger than the output it summarises.
FAILED_MAX_LINES = 200
FAILED_MAX_BYTES = 8 * 1024
#: Seconds the tool may take to answer one ``--advance-to`` question.
ADVANCE_TIMEOUT = 600.0
#: The window priority a train asks with: below the default, as the post-merge
#: sweep does, so a shadow measurement never queues ahead of a session's run
#: (claunch-ary2g.1.5, user decision d-prio). ``WORKERS`` is its xdist width.
PRIORITY = -1
WORKERS = 1

#: The tool's exit for "the gate's time budget cut this prefix off before any
#: failure" (``tools/preview_land.py``'s ``BUDGET_CANNOT_TELL``). Kept as a
#: number here because this module may run where the tool is not importable; a
#: test holds the two to the same value. It is neither a pass nor a failure:
#: the run saw nothing, and a red verdict would blame a candidate nobody
#: measured (claunch-715fj).
BUDGET_CANNOT_TELL = 6

_WINDOW_LINE = re.compile(r"^train-window:\s+(\d+)\s+(\S+)\s+excluded\s+(\d+)\s*$")
_LINE = re.compile(r"^train:\s+(\d+)\s+(\S+)\s+->\s+(\S+)\s+exit\s+(-?\d+)\s*$")


# --- the tool's output ------------------------------------------------------

def parse_lines(text: str) -> List[Dict[str, Any]]:
    """The ``train: <n> <ref> -> <tree> exit <code>`` lines of the tool's output.

    ``-`` in the ref or tree place is None (a failed prefix has no ref; a
    conflicted one has neither -- the .1.2 INTERFACE CONTRACT and CONTRACT
    ADD comments). Other lines are ignored. The ``code`` is whatever the tool
    printed, so a code this store does not know arrives here unchanged and
    :func:`classify_line` decides what it means."""
    out = []
    for line in (text or "").splitlines():
        m = _LINE.match(line.strip())
        if not m:
            continue
        n, ref, tree, code = m.groups()
        out.append({"n": int(n), "ref": None if ref == "-" else ref,
                    "tree": None if tree == "-" else tree, "exit": int(code)})
    return out


#: What one train line means. ``green`` passed, ``red`` saw a failure,
#: ``conflict`` could not be built, ``budget_cannot_tell`` was cut off by the
#: gate's time budget, ``cannot_tell`` is any other code this store has no rule
#: for. The two that are not answers stop the train and leave the candidate
#: waiting (``queued``) -- only ``green``, ``red`` and ``conflict`` are written
#: to a candidate.
GREEN, RED, CONFLICT_VERDICT = "green", "red", "conflict"


def classify_line(line: Dict[str, Any]) -> str:
    """The meaning of one ``train:`` line from its exit code.

    One function, read by :func:`judge` and by the receipt's ``red_prefixes``,
    so a code can never be a failure for one of them and something else for the
    other (claunch-715fj). Only ``1`` is a failure: it is what the tool exits
    when the measurement saw a failing test."""
    code = int(line["exit"])
    if code == 0:
        return GREEN
    if code == 1:
        return RED
    if code == 3:
        return CONFLICT_VERDICT
    if code == BUDGET_CANNOT_TELL:
        return "budget_cannot_tell"
    return "cannot_tell"


def parse_window_lines(text: str) -> List[Dict[str, Any]]:
    """The ``train-window: <n> <where> excluded <k>`` lines: where each prefix ran."""
    out = []
    for line in (text or "").splitlines():
        m = _WINDOW_LINE.match(line.strip())
        if m:
            out.append({"n": int(m.group(1)), "where": m.group(2),
                        "excluded": int(m.group(3))})
    return out


#: Lines that name a failing test, across the runners this tool measures:
#: pytest's ``FAILED tests/x.py::name`` and ``= FAILURES =`` header, and
#: node --test's ``✖ name`` and ``failing tests:`` trailer. Matched at the start
#: of a stripped line so an assertion body quoting one of them does not count.
_FAILED = re.compile(r"^\s*(?:✖|not ok\b|FAILED\b|failing tests:|={2,}\s*FAILURES\s*={2,})")


def keep_output(text: str, head: int, tail: int) -> Tuple[str, Dict[str, Any]]:
    """Both ends of ``text``, and what was cut: ``(kept, meta)``.

    ``meta`` is ``{from, chars, of}`` -- ``from`` is ``whole`` when nothing was
    cut, else ``head+tail``; ``of`` is the whole length. A stored copy that kept
    only the tail could not say which end it lost, so a reader could not tell
    whether the failing test's name or the verdict summary was the part missing
    (claunch-o1icw)."""
    text = text or ""
    if len(text) <= head + tail:
        return text, {"from": "whole", "chars": len(text), "of": len(text)}
    kept = (text[:head] + f"\n… {len(text) - head - tail} chars between …\n"
            + text[-tail:])
    return kept, {"from": "head+tail", "chars": len(kept), "of": len(text)}


def failing_lines(text: str) -> List[Dict[str, Any]]:
    """The lines that name a failing test, each with its 1-based line number.

    A marker line plus :data:`FAILED_CONTEXT` lines either side, deduplicated,
    capped at :data:`FAILED_MAX_LINES`/:data:`FAILED_MAX_BYTES`. The marker set
    covers pytest and node --test, so a receipt from either kind of checkout
    names what went red without the output having to be reproduced. No prefix is
    attributed: the tool prints its verdict lines after the sections, so which
    prefix a line belongs to is not readable here (``red_prefixes`` lists the
    prefixes that failed, from the verdict lines)."""
    lines = (text or "").splitlines()
    wanted = set()
    for index, line in enumerate(lines):
        if _FAILED.match(line):
            for near in range(max(0, index - FAILED_CONTEXT),
                              min(len(lines), index + FAILED_CONTEXT + 1)):
                wanted.add(near)
    out: List[Dict[str, Any]] = []
    size = 0
    for index in sorted(wanted):
        entry = {"at": index + 1, "text": lines[index][:500]}
        size += len(entry["text"]) + 1
        if len(out) >= FAILED_MAX_LINES or size > FAILED_MAX_BYTES:
            break
        out.append(entry)
    return out


def judge(members: Sequence[Dict[str, Any]], lines: Sequence[Dict[str, Any]],
          exit_code: int) -> List[Dict[str, Any]]:
    """Each member's verdict from one train run, in member order.

    ``members`` are ``{issue, tip, issues?}`` in train order (prefix n is
    member n; ``issues`` are every candidate sharing that tip). Returns
    ``{issue, issues, tip, verdict, ref, tree, note}`` where ``verdict`` is
    green, red, conflict or queued (not measured: the train stopped in front
    of it, or the tool could not run). Red is attributed to the first failed
    prefix only: the tool stops there, so the prefix before it passed."""
    by_n = {line["n"]: line for line in lines}
    out = []
    stopped = None
    for i, member in enumerate(members, 1):
        line = by_n.get(i)
        row = {"issue": member["issue"], "tip": member["tip"], "ref": None, "tree": None,
               "issues": list(member.get("issues") or [member["issue"]])}
        if stopped is not None or line is None:
            if exit_code == 2 and not lines:
                note = "tool could not run (exit 2)"
            elif stopped is not None:
                note = f"not measured: train stopped at prefix {stopped}"
            else:
                note = f"no line for prefix {i} (tool exit {exit_code})"
            row.update(verdict="queued", note=note)
            out.append(row)
            continue
        what = classify_line(line)
        if what == GREEN:
            row.update(verdict="green", ref=line["ref"], tree=line["tree"],
                       note=f"prefix {i} passed")
        elif what == RED:
            row.update(verdict="red", tree=line["tree"],
                       note=f"prefix {i} failed; prefix {i - 1} passed")
            stopped = i
        elif what == CONFLICT_VERDICT:
            row.update(verdict="conflict", note=f"prefix {i} conflicts")
            stopped = i
        elif what == "budget_cannot_tell":
            # Not green and not red (claunch-hnv43): the budget ended the run
            # before a failure was seen, so the candidate waits instead of
            # carrying a verdict nobody measured (claunch-715fj).
            row.update(verdict="queued",
                       note=f"prefix {i} budget cannot tell: the time budget ended "
                            f"the run before a failure; not green, not red")
            stopped = i
        else:
            row.update(verdict="queued", note=f"prefix {i} exit {line['exit']}")
            stopped = i
        out.append(row)
    return out


def train_argv(command: Sequence[str], base: str, tips: Sequence[str],
               scratch: Optional[str] = None) -> List[str]:
    argv = [*command, "--train", "--base", base]
    for tip in tips:
        argv += ["--branch", tip]
    if scratch:
        argv += ["--scratch", str(scratch)]
    return argv


def run_tool(argv: Sequence[str], *, cwd: str, env: Optional[Dict[str, str]] = None,
             timeout: float = TOOL_TIMEOUT,
             runner: Callable[..., Any] = subprocess.run) -> Dict[str, Any]:
    """The one subprocess boundary: run the train tool, return its exit and output.

    A tool that cannot be started or runs past ``timeout`` answers exit 2
    (cannot run) -- the same code the tool gives for its own refusals."""
    try:
        proc = runner(list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                      capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return {"exit": 2, "output": out + f"\nmerge-train: tool timed out after {timeout:.0f}s"}
    except OSError as exc:
        return {"exit": 2, "output": f"merge-train: tool did not start: {exc}"}
    output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    return {"exit": int(proc.returncode), "output": output}


def supports_advance(checkout: str) -> bool:
    """Whether the checkout's tool answers ``--train --advance-to`` (claunch-ary2g.1.5)."""
    try:
        text = (Path(checkout) / TOOL_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return '"--advance-to"' in text


def advance_argv(command: Sequence[str], old_base: str, target: str, tips: Sequence[str],
                 scratch: Optional[str] = None) -> List[str]:
    argv = [*command, "--train", "--base", old_base, "--advance-to", target]
    for tip in tips:
        argv += ["--branch", tip]
    if scratch:
        argv += ["--scratch", str(scratch)]
    return argv


def supports_train(checkout: str) -> bool:
    """Whether the checkout's ``tools/preview_land.py`` has the ``--train`` mode.

    Read from the file, not run: a checkout from before claunch-ary2g.1.1 has
    no train mode, and the clock leaves its repository alone."""
    try:
        text = (Path(checkout) / TOOL_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return '"--train"' in text or "'--train'" in text


def supports_prepare(checkout: str) -> bool:
    """Whether the checkout's tool can prepare its train worktree before the grant.

    Read from the file, not run, like :func:`supports_train`: an older tool
    would answer ``--prepare`` with argparse's exit 2 and the train would never
    measure (claunch-zi78r)."""
    try:
        text = (Path(checkout) / TOOL_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return '"--prepare"' in text or "'--prepare'" in text


def supports_window_env(checkout: str) -> bool:
    """Whether the checkout's ``test_window`` reads the request-default envs.

    Read from the file, like :func:`supports_prepare`: an older checkout would
    ignore ``CLAUNCH_WINDOW_PRIORITY`` and queue each prefix at priority 0 as an
    ordinary run, so the train keeps its own train-wide grant there."""
    try:
        text = (Path(checkout) / "src" / "claude_launcher" / "test_window.py").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return False
    return all(name in text for name in ("CLAUNCH_WINDOW_PRIORITY", "CLAUNCH_WINDOW_WAIT",
                                         "CLAUNCH_WINDOW_MAX_WORKERS"))


def prepare_argv(command: Sequence[str], base: str, tips: Sequence[str],
                 scratch: Optional[str] = None) -> List[str]:
    """The train's argv in its prepare mode: build the worktree, measure nothing."""
    return [*train_argv(command, base, tips, scratch), "--prepare"]


# --- git helpers ------------------------------------------------------------

def _git(repo: str, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def rev(repo: str, spec: str) -> Optional[str]:
    try:
        proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{spec}^{{commit}}")
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def alone_on_base(repo: str, base: str, tip: str, tree: Optional[str]) -> bool:
    """Whether ``tree`` is exactly ``base`` merged with ``tip`` -- the shape a
    measurement of that candidate by itself leaves (claunch-memfz).

    :meth:`Store.ready` steps over rows whose verdict is in, and that is only
    safe for a green whose train was that candidate alone: the leader merges the
    batch onto ``base`` and expects this tree back (integrate-train-compare 4).
    A green measured on a longer prefix -- ``merge_train_length`` above the
    default, or a train that carried a row later turned red -- has a cumulative
    tree, and offering it as "the green past a skipped row" would land the batch
    on a different tree *after* master advanced, which the leader does not undo.
    Measured here rather than read from ``train_ref``: the ref is keyed by base
    and prefix position only, so two separately measured trains overwrite each
    other's refs and a ``/1`` ref does not prove the train had one member.

    ``True`` means "measured alone"; anything unreadable (no such tip, a
    conflict, no git) is ``False`` -- ready answers no row rather than a row the
    leader cannot verify.
    """
    if not tree:
        return False
    try:
        proc = _git(repo, "merge-tree", "--write-tree", base, tip)
    except (OSError, subprocess.SubprocessError):
        return False
    parts = (proc.stdout or "").split()
    return proc.returncode == 0 and bool(parts) and parts[0] == tree


def ensure_commit(repo: str, tip: str, branch: str = "", remote: str = "origin") -> bool:
    """Whether ``tip`` names a commit in the checkout's object store, fetching
    ``branch`` from ``remote`` when it does not (a PR row's tip may live on the
    remote only).

    The test is whether :func:`rev` resolves the spec at all, not whether what
    it returns equals the string it was given: ``rev-parse`` always answers
    with the full 40 characters, so comparing that answer to the row's own
    string is false for every abbreviated tip however many times it is
    retried. claunch-9k0nf measured a landing row stored as ``819ad0886045``
    and six trains that exited 2 on it, the fetch-then-recheck path included.
    Normalising the tip where a row is enqueued was the alternative and was
    not taken: it leaves every row already stored short unresolved, and the
    other paths that write a row would each have to remember to do it."""
    if rev(repo, tip) is not None:
        return True
    if branch:
        try:
            _git(repo, "fetch", "--quiet", remote, f"refs/heads/{branch}", timeout=300)
        except (OSError, subprocess.SubprocessError):
            return False
    return rev(repo, tip) is not None


def prune_train_refs(repo: str, keep: Iterable[str]) -> List[str]:
    """Delete ``refs/claunch/train/<base>/`` namespaces whose base is not in
    ``keep``. Nothing else removes an old base's refs, and merge_ready scans
    every train ref (s7431-b review of claunch-ary2g.1.1). Returns the refs
    deleted."""
    keep = {k for k in keep if k}
    try:
        proc = _git(repo, "for-each-ref", "--format=%(refname)", TRAIN_NS.rstrip("/"))
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    gone = []
    for ref in proc.stdout.split():
        parts = ref[len(TRAIN_NS):].split("/")
        if parts and parts[0] not in keep:
            gone.append(ref)
    if gone:
        stdin = "".join(f"delete {ref}\n" for ref in gone)
        try:
            # bytes, not text: a text-mode pipe on Windows writes CRLF, and
            # update-ref reads each ref name with a trailing CR: no such ref,
            # nothing deleted.
            subprocess.run(["git", "-C", str(repo), "update-ref", "--stdin"],
                           input=stdin.encode("utf-8"), capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return []
    return gone


# --- the store --------------------------------------------------------------

def default_database() -> Path:
    from .daemon import paths
    return paths.base_home() / "daemon" / "merge-train.sqlite3"


class Store:
    def __init__(self, database=None):
        self.database = Path(database or default_database())
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS candidates (
                    repo TEXT NOT NULL, checkout TEXT NOT NULL, target TEXT NOT NULL,
                    issue TEXT NOT NULL, leader TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT '', tip TEXT NOT NULL,
                    seq INTEGER NOT NULL DEFAULT 0, requested_at TEXT NOT NULL DEFAULT '',
                    row_status TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL, pos INTEGER NOT NULL DEFAULT 0,
                    base TEXT NOT NULL DEFAULT '', tree TEXT, ref TEXT,
                    train TEXT, receipt TEXT, note TEXT NOT NULL DEFAULT '',
                    remeasures INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY (repo, issue)
                );
                CREATE TABLE IF NOT EXISTS trains (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL, checkout TEXT NOT NULL,
                    target TEXT NOT NULL, base TEXT NOT NULL, members TEXT NOT NULL,
                    status TEXT NOT NULL, pid INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, started REAL NOT NULL DEFAULT 0,
                    finished REAL NOT NULL DEFAULT 0, exit INTEGER,
                    output TEXT NOT NULL DEFAULT '', receipt TEXT,
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
                    repo TEXT NOT NULL, issue TEXT NOT NULL, tip TEXT NOT NULL,
                    state TEXT NOT NULL, base TEXT NOT NULL DEFAULT '',
                    train TEXT, row_status TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS repos (
                    repo TEXT PRIMARY KEY, checkout TEXT NOT NULL, target TEXT NOT NULL,
                    base TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
                    updated REAL NOT NULL
                );
            """)
            # claunch-ary2g.1.5: a store from before it lacks these columns.
            for table, column in (("candidates", "valid_base"), ("trains", "checked_base")):
                have = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
                if column not in have:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL "
                               "DEFAULT ''")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(str(self.database), timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    # -- transitions --

    @staticmethod
    def _event(db, repo, issue, tip, state, *, base="", train=None, row_status="", note="",
               now=None):
        db.execute("INSERT INTO events (at,repo,issue,tip,state,base,train,row_status,note) "
                   "VALUES (?,?,?,?,?,?,?,?,?)",
                   (now or time.time(), repo, issue, tip, state, base or "", train,
                    row_status or "", note or ""))

    def _set(self, db, row, state, *, now, note="", **fields):
        cols = {"state": state, "note": note, "updated": now, **fields}
        if state not in ("green", "measuring"):
            # The advance check's ``valid_base`` is a standing the row holds
            # until something disproves it. Going into a train does not: a row
            # measured again is still green on the base it was carried to, and
            # ``_cancel`` reads this value to put it back there instead of into
            # the queue (s469's ruling, 2026-12-08). Leaving green for good --
            # queued, stale, invalid, red, conflict -- does drop it.
            cols.setdefault("valid_base", "")
        db.execute(f"UPDATE candidates SET {','.join(k + '=?' for k in cols)} "
                   "WHERE repo=? AND issue=?", (*cols.values(), row["repo"], row["issue"]))
        self._event(db, row["repo"], row["issue"], fields.get("tip", row["tip"]), state,
                    base=fields.get("base", row["base"]), train=fields.get("train", row["train"]),
                    row_status=row["row_status"], note=note, now=now)

    def note_repo(self, repo, checkout, target, base, note="", now=None):
        with self.connect() as db:
            db.execute("INSERT INTO repos (repo,checkout,target,base,note,updated) "
                       "VALUES (?,?,?,?,?,?) ON CONFLICT(repo) DO UPDATE SET "
                       "checkout=excluded.checkout,target=excluded.target,base=excluded.base,"
                       "note=excluded.note,updated=excluded.updated",
                       (repo, checkout, target, base or "", note, now or time.time()))

    def reconcile(self, repo: str, checkout: str, target: str, base: str,
                  rows: Sequence[Dict[str, Any]], now: Optional[float] = None,
                  defer_moved: bool = False) -> List[str]:
        """Bring the candidates of ``repo`` in line with its landing rows and
        the target's current tip ``base``.

        Returns the ids of running trains that must be stopped: a member's tip
        changed (invalid), a member left the queue, or the base moved (stale).
        With ``defer_moved`` a moved base undoes nothing here: the clock asks
        :meth:`advance_jobs` which measurements the advance reaches. Rows are ``{issue, tip, seq, branch?, status?, leader?, at?}``; settled
        rows (landed, rejected) are not candidates."""
        now = now or time.time()
        live = {}
        for row in rows:
            if not row.get("issue") or not row.get("tip"):
                continue
            if str(row.get("status") or "") in SETTLED_ROWS:
                continue
            prev = live.get(row["issue"])
            if prev is None or int(row.get("seq") or 0) > int(prev.get("seq") or 0):
                live[row["issue"]] = row
        cancel = set()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            running = {t["id"]: t for t in db.execute(
                "SELECT * FROM trains WHERE repo=? AND status='running'", (repo,))}
            moved = set() if defer_moved else {
                t["id"] for t in running.values() if t["base"] != base}
            cancel |= moved
            existing = {r["issue"]: r for r in db.execute(
                "SELECT * FROM candidates WHERE repo=?", (repo,))}
            for issue, cand in existing.items():
                if issue in live:
                    continue
                if cand["train"] in running:
                    cancel.add(cand["train"])
                db.execute("DELETE FROM candidates WHERE repo=? AND issue=?", (repo, issue))
                self._event(db, repo, issue, cand["tip"], "left", base=cand["base"],
                            row_status=cand["row_status"], note="left the landing queue", now=now)
            for issue, row in live.items():
                fields = {"checkout": checkout, "target": target,
                          "leader": str(row.get("leader") or ""),
                          "branch": str(row.get("branch") or ""),
                          "seq": int(row.get("seq") or 0),
                          "requested_at": str(row.get("at") or ""),
                          "row_status": str(row.get("status") or "")}
                cand = existing.get(issue)
                if cand is None:
                    db.execute("INSERT INTO candidates (repo,checkout,target,issue,leader,branch,"
                               "tip,seq,requested_at,row_status,state,created,updated) VALUES "
                               "(?,?,?,?,?,?,?,?,?,?,'queued',?,?)",
                               (repo, checkout, target, issue, fields["leader"], fields["branch"],
                                row["tip"], fields["seq"], fields["requested_at"],
                                fields["row_status"], now, now))
                    self._event(db, repo, issue, row["tip"], "queued",
                                row_status=fields["row_status"], note="requested", now=now)
                    continue
                db.execute(f"UPDATE candidates SET {','.join(k + '=?' for k in fields)} "
                           "WHERE repo=? AND issue=?", (*fields.values(), repo, issue))
                cand = dict(cand, **fields)
                if cand["tip"] != row["tip"]:
                    if cand["train"] in running:
                        cancel.add(cand["train"])
                    self._set(db, cand, "invalid", now=now, tip=row["tip"], base="", tree=None,
                              ref=None, train=None, receipt=None, remeasures=0,
                              note=f"tip changed {cand['tip'][:12]} -> {row['tip'][:12]} "
                                   "after the request")
                elif (cand["state"] == "green" and not defer_moved
                      and base not in (cand["base"], cand["valid_base"])):
                    self._set(db, cand, "stale", now=now, train=None,
                              note=f"base moved {cand['base'][:12]} -> {base[:12]}")
                elif cand["state"] == "measuring" and cand["train"] in moved:
                    self._set(db, cand, "stale", now=now, train=None,
                              note=f"base moved to {base[:12]} while measuring")
            self._order(db, repo)
            for tid in cancel:
                self._cancel(db, tid, "superseded: base moved or a member changed", now)
            db.execute("INSERT INTO repos (repo,checkout,target,base,note,updated) "
                       "VALUES (?,?,?,?,'',?) ON CONFLICT(repo) DO UPDATE SET "
                       "checkout=excluded.checkout,target=excluded.target,base=excluded.base,"
                       "note='',updated=excluded.updated", (repo, checkout, target, base, now))
        return sorted(cancel)

    @staticmethod
    def _order(db, repo):
        rows = db.execute("SELECT issue FROM candidates WHERE repo=? ORDER BY seq,created,issue",
                          (repo,)).fetchall()
        for pos, r in enumerate(rows, 1):
            db.execute("UPDATE candidates SET pos=? WHERE repo=? AND issue=?",
                       (pos, repo, r["issue"]))

    def _cancel(self, db, tid, detail, now, state="queued"):
        t = db.execute("SELECT * FROM trains WHERE id=?", (tid,)).fetchone()
        if t is None or t["status"] != "running":
            return
        db.execute("UPDATE trains SET status='cancelled',finished=?,detail=? WHERE id=?",
                   (now, detail, tid))
        for cand in db.execute("SELECT * FROM candidates WHERE train=? AND state='measuring'",
                               (tid,)).fetchall():
            # A green the advance check already carried stands on the new base:
            # undoing this train is not evidence against it, so it goes back to
            # ``green`` (with the ``valid_base`` it holds) rather than to the
            # queue (s469's ruling, 2026-12-08). Every other measuring row is
            # undone as before.
            if cand["valid_base"]:
                self._set(db, cand, "green", now=now, train=None,
                          note=f"train {tid} {detail}; kept: valid on "
                               f"{cand['valid_base'][:12]}")
                continue
            self._set(db, cand, state, now=now, train=None, note=f"train {tid} {detail}")

    # -- trains --

    def next_members(self, repo: str, base: str,
                     length: int = DEFAULT_LENGTH) -> List[Dict[str, Any]]:
        """The next train of ``repo``: the first ``length`` tips in queue order
        that still have to be measured on ``base``, or [] when there are none.

        One member per tip: the candidates sharing a tip are listed in its
        ``issues`` (in queue order) and measured once. Red and conflict
        candidates are out of the train until their tip changes.

        **A green measured on ``base`` itself holds no slot** -- there is
        nothing left for the train to measure, so choosing ``length`` rows before
        asking left the queue's first waiting candidate unmeasured (claunch-vbict:
        ``1 green claunch-3gcvz`` in front of ``2 queued claunch-tbsay.2``, and
        ``next_members`` answered []). It still belongs to the train: the tool
        stacks the members in order, and a row left out of the chain would be
        measured with a prefix the leader does not merge.

        **A green measured on an older base is measured again here.** The
        advance check carries such a green with ``valid_base`` set, and that
        value means only that the move reached no code path the train read
        (``_advance_from``) -- it does not make the two bases' trees equal, so a
        prefix built on the old base is not the tree the leader merges. Measured
        2026-12-08: an old-base prefix ``6641d4741f`` against the leader's
        ``13cce27e73`` (claunch-vbict, claunch-5yike). ``merge_ready``'s
        ``_train_covers`` accepts a ref only when its first parent has the
        target's tree, so such a ref can never stand for a row landing on the
        new base; re-measuring is what makes the prefix tree the leader's tree
        by construction.

        ``valid_base`` is therefore read as a reason *to* measure, never as a
        reason to skip. A condition on it that lets a row pass unmeasured brings
        the defect back in the other direction.

        A green on ``base`` is carried in the chain *and measured again* when
        something behind it has to run: the tool starts from ``base``, so the
        prefix the leader merges for the rows behind it is built by merging this
        row again. It spends no slot of ``length`` because the row needs no
        measurement of its own -- but it is written as ``measuring`` like every
        other member, which is what keeps ``advance_jobs``' ``green`` kind off
        it while the train runs (s469's ruling, 2026-12-08: moving a carried row
        out of ``measuring`` hands its advance question to a second job that
        measures the same tree twice and leaves the row without ``valid_base``).

        A tip whose candidates are all green on ``base`` yields no train."""
        with self.connect() as db:
            rows = db.execute("SELECT * FROM candidates WHERE repo=? AND state IN "
                              "('queued','stale','invalid','green') ORDER BY pos",
                              (repo,)).fetchall()
        by_tip: Dict[str, Dict[str, Any]] = {}
        slots = 0
        for r in rows:
            r = dict(r)
            if r["tip"] in by_tip:
                # the other rows of a tip already picked are measured with it
                by_tip[r["tip"]]["issues"].append(r["issue"])
                by_tip[r["tip"]]["rows"].append(r)
                continue
            if r["state"] == "green" and r["base"] == base:
                # measured on this base: a link in the chain, but not a slot --
                # there is nothing left to measure for it. A carried green (its
                # base is an older one) falls through and takes a slot.
                if slots >= max(1, int(length)):
                    continue
                by_tip[r["tip"]] = dict(r, issues=[r["issue"]], rows=[r])
                continue
            if slots >= max(1, int(length)):
                continue
            by_tip[r["tip"]] = dict(r, issues=[r["issue"]], rows=[r])
            slots += 1
        members = list(by_tip.values())
        # Something has to be measured, and what counts is the base the row was
        # really measured on: a carried green (``valid_base`` set, ``base`` an
        # older one) is green and still has to be measured here. ``valid_base``
        # never answers this question.
        if not any(c["state"] in WAITING or c["base"] != base
                   for m in members for c in m["rows"]):
            return []
        for m in members:
            m.pop("rows")
        return members

    def begin(self, repo: str, base: str, members: Sequence[Dict[str, Any]],
              now: Optional[float] = None) -> Dict[str, Any]:
        now = now or time.time()
        tid = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)) + "-" + secrets.token_hex(3)
        first = members[0]
        # One base, one tree: the tool merges onto the same base the candidates
        # were judged against, and the receipt names no other (claunch-vbict).
        body = [{"issue": m["issue"], "tip": m["tip"], "branch": m.get("branch") or "",
                 "issues": list(m.get("issues") or [m["issue"]])} for m in members]
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO trains (id,repo,checkout,target,base,members,status,created)"
                       " VALUES (?,?,?,?,?,?,'running',?)",
                       (tid, repo, first["checkout"], first["target"], base, json.dumps(body),
                        now))
            for n, m in enumerate(body, 1):
                for issue in m["issues"]:
                    cand = db.execute("SELECT * FROM candidates WHERE repo=? AND issue=?",
                                      (repo, issue)).fetchone()
                    if cand is None:
                        continue
                    self._set(db, cand, "measuring", now=now, train=tid, base=base,
                              note=f"prefix {n} of train {tid}")
        return self.train(tid)

    def spawned(self, tid: str, pid: int, now: Optional[float] = None):
        with self.connect() as db:
            db.execute("UPDATE trains SET pid=?,started=? WHERE id=? AND status='running'",
                       (int(pid), now or time.time(), tid))

    def train(self, tid: str) -> Optional[Dict[str, Any]]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM trains WHERE id=?", (tid,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["members"] = json.loads(out["members"])
        return out

    def running(self, repo: Optional[str] = None) -> List[Dict[str, Any]]:
        """The trains measuring now, or only those of ``repo``.

        The clock asks with a repository to keep one train per repository
        (claunch-pe24z); the concurrency cap is counted on the unfiltered
        call."""
        with self.connect() as db:
            sql = "SELECT id FROM trains WHERE status='running'"
            args: tuple = ()
            if repo:
                sql += " AND repo=?"
                args = (repo,)
            ids = [r["id"] for r in db.execute(sql + " ORDER BY created", args)]
        return [self.train(i) for i in ids]

    def cancel(self, tid: str, detail: str, now: Optional[float] = None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._cancel(db, tid, detail, now or time.time())

    def finish(self, tid: str, exit_code: int, output: str, receipt: Optional[str] = None,
               detail: str = "", now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Record a train's result and each member's verdict.

        A train that is no longer running (cancelled while the tool ran) keeps
        its cancel: its members were already put back. Returns the verdicts
        applied ([] when none was)."""
        now = now or time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            t = db.execute("SELECT * FROM trains WHERE id=?", (tid,)).fetchone()
            if t is None:
                raise ValueError(f"unknown train {tid}")
            if t["status"] != "running":
                return []
            members = json.loads(t["members"])
            verdicts = judge(members, parse_lines(output), int(exit_code))
            status = "failed" if int(exit_code) == 2 and not parse_lines(output) else "done"
            # claunch-o1icw: the database keeps both ends of the output, not its
            # last 20000 chars -- a failing prefix's section can be printed long
            # before the verdicts, and its name is what a reader re-measures for.
            stored, _kept_meta = keep_output(output, OUTPUT_HEAD, OUTPUT_TAIL)
            db.execute("UPDATE trains SET status=?,finished=?,exit=?,output=?,receipt=?,detail=? "
                       "WHERE id=?", (status, now, int(exit_code), stored, receipt,
                                      detail, tid))
            carried = t["checked_base"] or ""
            for v in verdicts:
                for issue in v["issues"]:
                    cand = db.execute("SELECT * FROM candidates WHERE repo=? AND issue=?",
                                      (t["repo"], issue)).fetchone()
                    if cand is None or cand["train"] != tid or cand["tip"] != v["tip"]:
                        continue  # left, or changed tip while measured: reconcile owns it
                    if v["verdict"] == "red" and cand["remeasures"] < AUTO_REMEASURE_LIMIT:
                        self._set(db, cand, "queued", now=now, train=None, tree=v["tree"],
                                  receipt=receipt, remeasures=cand["remeasures"] + 1,
                                  note="auto remeasure after a red: " + v["note"])
                        continue
                    fields = {"train": None if v["verdict"] == "queued" else tid,
                              "receipt": receipt}
                    if v["verdict"] in ("green", "red", "conflict"):
                        fields.update(tree=v["tree"], ref=v["ref"])
                    note = v["note"]
                    if v["verdict"] == "green" and carried:
                        # The advance to ``carried`` was judged while it ran: the
                        # green stands there too (advance_result).
                        fields["valid_base"] = carried
                        note += f"; valid on {carried[:12]} (advance checked while measuring)"
                    self._set(db, cand, v["verdict"], now=now, note=note, **fields)
        return verdicts

    # -- a moved base (claunch-ary2g.1.5) --

    def advance_jobs(self, repo: str, base: str) -> List[Dict[str, Any]]:
        """The measurements of ``repo`` the advance to ``base`` has not been
        judged against yet, one question each for the tool's ``--advance-to``:

        * ``{kind: train, train, old, tips}`` -- a running train on another base;
        * ``{kind: green, train, old, tips, issues}`` -- the greens one train
          left on another base, with the tips of its prefixes up to the last of
          them (a prefix stands for everything below it)."""
        jobs: List[Dict[str, Any]] = []
        for t in self.running():
            if t["repo"] == repo and t["base"] != base and t.get("checked_base") != base:
                jobs.append({"kind": "train", "train": t["id"], "old": t["base"],
                             "tips": [m["tip"] for m in t["members"]]})
        with self.connect() as db:
            greens = [dict(r) for r in db.execute(
                "SELECT * FROM candidates WHERE repo=? AND state='green' AND base!=? "
                "AND valid_base!=? ORDER BY pos", (repo, base, base))]
        by_train: Dict[Any, List[Dict[str, Any]]] = {}
        for c in greens:
            by_train.setdefault((c["train"], c["base"]), []).append(c)
        for (tid, old), cands in by_train.items():
            train = self.train(tid) if tid else None
            tips = [m["tip"] for m in train["members"]] if train else []
            wanted = {c["tip"] for c in cands}
            last = max((i for i, tip in enumerate(tips) if tip in wanted), default=-1)
            jobs.append({"kind": "green", "train": tid, "old": old,
                         "tips": tips[:last + 1], "issues": [c["issue"] for c in cands]})
        return jobs

    def advance_result(self, repo: str, job: Dict[str, Any], base: str, code: int,
                       note: str = "", now: Optional[float] = None) -> Optional[str]:
        """Apply the tool's answer to one :meth:`advance_jobs` question.

        ``0`` (the advance reaches nothing the measurement read): a train keeps
        running and its greens will be valid on ``base``; greens are carried
        there. Anything else: the train is stopped (returns its id, whose
        runner the caller stops) and its members are ``stale``; greens are
        ``stale``. A green job without its train's tips is ``stale`` too."""
        now = now or time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if job["kind"] == "train":
                t = db.execute("SELECT * FROM trains WHERE id=?", (job["train"],)).fetchone()
                if t is None or t["status"] != "running":
                    return None
                if int(code) == 0:
                    db.execute("UPDATE trains SET checked_base=?,detail=? WHERE id=?",
                               (base, f"advance to {base[:12]} reaches nothing: {note}"[:2000],
                                job["train"]))
                    return None
                self._cancel(db, job["train"], f"stopped: base moved to {base[:12]} and the "
                                               f"advance reaches the train (exit {code})",
                             now, state="stale")
                return job["train"]
            for issue in job.get("issues") or []:
                cand = db.execute("SELECT * FROM candidates WHERE repo=? AND issue=? AND "
                                  "state='green'", (repo, issue)).fetchone()
                if cand is None:
                    continue
                if int(code) == 0 and job.get("tips"):
                    db.execute("UPDATE candidates SET valid_base=?,updated=? WHERE repo=? AND "
                               "issue=?", (base, now, repo, issue))
                    self._event(db, repo, issue, cand["tip"], "carried", base=base,
                                train=cand["train"], row_status=cand["row_status"],
                                note=f"green on {cand['base'][:12]} stands on {base[:12]}: "
                                     f"{note}"[:500], now=now)
                else:
                    self._set(db, cand, "stale", now=now, train=None,
                              note=f"base moved {cand['base'][:12]} -> {base[:12]} (exit {code}); "
                                   f"{note}"[:500])
        return None

    def kept_bases(self, repo: str) -> set:
        """Bases whose train refs a green still stands on (do not prune them)."""
        with self.connect() as db:
            return {r["base"] for r in db.execute(
                "SELECT DISTINCT base FROM candidates WHERE repo=? AND state='green'", (repo,))}

    # -- reads --

    def last_clock_release(self) -> Dict[str, float]:
        """``{repo: last release}`` -- when each repository last let the clock go.

        The clock picks the repository to measure next, and one train runs at
        a time across repositories (DESIGN C2). Without this the pick follows
        the ``repos`` table's insertion order, so a repository that is always
        busy starves every other one -- measured 2026-11-30: gds6 re-formed a
        train within seconds of its last, twice, and claunch's seven
        candidates were never picked (claunch-hfcgw).

        The value is the moment a repository last *released* the clock -- the
        finish if it has one, else the creation. Ordering by the creation
        alone would hand the clock back to a repository that just finished a
        long train, since its creation is the oldest when it lets go.
        """
        with self.connect() as db:
            rows = db.execute(
                "SELECT repo, MAX(CASE WHEN finished > 0 THEN finished ELSE created END) "
                "FROM trains GROUP BY repo").fetchall()
        return {row[0]: float(row[1] or 0) for row in rows}

    def status(self, repo: Optional[str] = None) -> Dict[str, Any]:
        with self.connect() as db:
            where, args = ("WHERE repo=?", (repo,)) if repo else ("", ())
            cands = [dict(r) for r in db.execute(
                f"SELECT * FROM candidates {where} ORDER BY repo,pos", args)]
            trains = [dict(r) for r in db.execute(
                f"SELECT id,repo,base,members,status,pid,created,started,finished,exit,receipt,"
                f"detail FROM trains {where} ORDER BY created DESC LIMIT 20", args)]
            repos = [dict(r) for r in db.execute(f"SELECT * FROM repos {where}", args)]
        for t in trains:
            t["members"] = json.loads(t["members"])
        return {"candidates": cands, "trains": trains, "repos": repos}

    def events(self, repo: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        with self.connect() as db:
            where, args = ("WHERE repo=?", (repo,)) if repo else ("", ())
            return [dict(r) for r in db.execute(
                f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?", (*args, int(limit)))]

    def ready(self, repo: Optional[str] = None,
              current_base: Optional[Callable[[str, str], Optional[str]]] = None,
              alone: Optional[Callable[[str, str, str, Optional[str]], bool]] = None
              ) -> List[Dict[str, Any]]:
        """The green run of each repository's queue on the target's current tip,
        in queue order: greens on that base from the front, stepping over rows
        whose verdict is already in (:data:`SKIPPED_STATES` -- red and
        conflict; claunch-memfz) while no row has been listed yet, and stopping
        at the first row that is neither green nor skippable -- a
        ``queued``/``stale``/``invalid``/``measuring``
        row has no verdict yet, and a green behind it was never measured on the
        prefix that row will contribute.

        **A skip may start the list and may not continue one** (the reviewer's
        second blocker on this change). Once a green has been listed, a row
        stepped over after it would leave that green as the leader's first
        merge and put the next green on top of it -- ``base + A + C``, which is
        neither C's ``tree`` nor a value the train measured. So the walk stops
        at the first skippable row that follows a listed one: the queue ``A
        green, B red, C green`` answers ``[A]``, and C waits for the next round
        on the moved base. The r19 shape is unchanged -- there the skipped rows
        start the queue, so ``[C]`` is still offered.

        **At most one green is offered once a row has been stepped over.** A
        row's ``tree`` is the tree of the train prefix it was measured as, and
        a leader merging a batch compares each row's tree after its merge
        (integrate-train-compare 4) and the previous row's tree before it (3).
        Those hold for a batch only while the rows were measured as one
        cumulative prefix. A row the train left out breaks that chain, and the
        greens behind it were measured against ``base`` alone (the default
        bundle is one candidate), so two of them do not compose: merging both
        lands on ``base + first + second``, which is neither row's ``tree``
        (measured with git: separate tips merge to a tree that differs from
        either single merge). The first such green is offered; the rest wait
        for the next round, where the moved base makes them ``stale`` and they
        are measured again on it.

        **That one green is offered only when its own train was that candidate
        alone** (``alone_on_base``: ``base`` merged with its tip equals its
        ``tree``). "Measured against ``base`` alone" is a property of the
        measurement, not of the queue: with ``merge_train_length`` above one --
        a setting the daemon reads -- a green's tree is the cumulative prefix,
        and a row of that prefix turning red later leaves a green that is green
        but was *not* measured alone (the reviewer's probe on this change: train
        ``[A, C]``, ``A`` red, ``C``'s tree is ``base + A + C``). Offering it
        past ``A`` would make the leader's compare 4 miss after master advanced.
        Such a green is not offered -- the walk stops there, and the moved base
        makes it ``stale`` for a measurement alone. This also keeps the leader's
        "the batch starts at prefix row 1" rule satisfied: an offered row's
        ``train_ref`` is the one a single-candidate train leaves.

        Each row also carries ``skipped_prefix``: the rows stepped over to reach
        it, ``{issue, state}`` each, in queue order (empty when nothing was
        stepped over) -- machine readable, so the leader can see that its batch
        omits rows the queue still holds rather than reading it as the whole
        queue.

        A green carried to the current tip (``valid_base``) is listed with the
        base it was really measured on, so the leader's comparison of ``p == 1``
        against the train's ``base`` stops on it until it has been measured on
        the tip -- which is what ``next_members`` schedules (claunch-vbict,
        claunch-5yike).

        A row in the train now is not green, so the run stops above it -- the
        same stop a queued row makes, and the reason this needs no case of its
        own: the leader merges the prefix from row 1 and only from row 1
        (improv-leader-v2's contiguity rule, claunch-ary2g.1.3.1), so a green
        below a measuring row must not be listed as row 1. The greens above it
        are still listed and are the prefix the leader can merge now (s469's
        ruling, 2026-12-08).

        ``current_base(checkout, target)`` reads the tip (git by default);
        ``alone(checkout, base, tip, tree)`` answers whether a tree is that
        candidate merged onto ``base`` by itself (``alone_on_base`` here). A
        repository whose tip cannot be read answers no rows."""
        current_base = current_base or rev
        alone = alone or alone_on_base
        out = []
        status = self.status(repo)
        by_repo: Dict[str, List[Dict[str, Any]]] = {}
        for c in status["candidates"]:
            by_repo.setdefault(c["repo"], []).append(c)
        for common, cands in by_repo.items():
            base = current_base(cands[0]["checkout"], cands[0]["target"])
            if not base:
                continue
            skipped: List[Dict[str, str]] = []
            prefix: List[Tuple[Dict[str, Any], List[Dict[str, str]]]] = []
            for c in cands:
                if c["state"] in SKIPPED_STATES:
                    if prefix:
                        # A skip may only start the list, never continue one
                        # (the reviewer's second blocker): a green already
                        # listed is what the leader merged first, so a row
                        # stepped over *after* it would put the next green on
                        # top of that merge -- ``base + A + C``, which is not
                        # C's tree (its failed compare 4). Stopping here keeps
                        # the batch A alone and leaves C in the queue.
                        break
                    # Its verdict is in, so the tree behind it was built
                    # without it (a train never takes these states) -- the walk
                    # goes on. Only the rows *after* it carry it as skipped.
                    skipped.append({"issue": c["issue"], "state": c["state"]})
                    continue
                if c["state"] != "green" or base not in (c["base"], c["valid_base"]):
                    break
                if skipped and not alone(c["checkout"], base, c["tip"], c["tree"]):
                    # Green, but measured on a prefix that carried a row this
                    # walk steps over: its tree is not ``base`` + itself, so the
                    # leader's compare 4 would miss after master advanced.
                    break
                prefix.append((c, [dict(s) for s in skipped]))
                if skipped:
                    # One green after a step-over is the whole list: a second
                    # was measured on ``base`` too, and the two do not compose.
                    break
            for c, carried in prefix:
                out.append({"repo": common, "issue": c["issue"], "tip": c["tip"],
                            "train_ref": c["ref"], "tree": c["tree"], "base": c["base"],
                            "skipped_prefix": carried})
        return out


# --- the runner (one train, in its own process) -----------------------------

#: The identity a train's measured runs name their basetemp by -- read by
#: ``tools/changed_tests.py`` (:data:`BASETEMP_SESSION_ENV` there).
#:
#: ``CLAUNCH_SESSION`` is dropped from the tool's environment because a train
#: is not a session (claunch-t9xko: the session binding reached the tool's
#: window bookkeeping and its board writes). But the tool then fell back to
#: its own ``worker`` default for the basetemp name, so every train -- and
#: every train's base-comparison run -- wrote into one ``worker`` namespace,
#: and the next train's prune deleted the oldest eight names out of it,
#: including a live train's tree (claunch-sav1d). This variable carries the
#: train's own identity instead, and nothing else in the tool reads it.
BASETEMP_SESSION_ENV = "CLAUNCH_BASETEMP_SESSION"


def train_session(tid: str) -> str:
    """The basetemp identity of one train: ``train-<tid>``.

    Same shape as a session name, so the tool's ``<session>c<stamp>`` name and
    its ``<session>c*`` glob work unchanged -- a train's prunes only ever see
    its own trees."""
    return f"train-{tid}"


def tool_env(base: Optional[Dict[str, str]] = None, *,
             session: Optional[str] = None) -> Dict[str, str]:
    """The tool's environment: the daemon's, without what binds it to the
    daemon's interpreter or session (a GIL build dies on ``PYTHON_GIL=0``,
    claunch-t9xko), plus the train's own basetemp identity in ``session``."""
    from .daemon import instance_manifest

    env = dict(os.environ if base is None else base)
    for name in instance_manifest.INTERPRETER_ONLY_ENV:
        env.pop(name, None)
    env.pop("CLAUNCH_SESSION", None)
    env.pop(BASETEMP_SESSION_ENV, None)
    if session:
        env[BASETEMP_SESSION_ENV] = session
    return env


def receipt_path(scratch: str, tid: str) -> Path:
    return Path(scratch) / f"merge-train-{tid}.json"


def prepare_env(session: Optional[str] = None) -> Dict[str, str]:
    """The tool's environment with no window identity in it.

    The preparation runs before the grant is asked for (claunch-zi78r), so a
    grant this process inherited from whoever started the daemon must not ride
    along: a nested process reading ``CLAUNCH_WINDOW_GRANT_ID`` would believe a
    window covers it, and the install would count against a grant the train has
    not taken."""
    from . import test_window

    env = tool_env(session=session)
    for name in (test_window.WINDOW_MODE_ENV, test_window.WINDOW_GRANT_ENV,
                 test_window.WINDOW_CLASS_ENV, test_window.WINDOW_WORKERS_ENV,
                 test_window.WINDOW_REPORT_ENV, test_window.WINDOW_RESULT_FILE_ENV,
                 test_window.WINDOW_REQUESTED_BY_ENV, test_window.WINDOW_BORROW_ENV,
                 test_window.WINDOW_DEFER_RUNNER_ENV):
        env.pop(name, None)
    return env


def run_train(store: Store, tid: str, scratch: str, *,
              command: Sequence[str] = DEFAULT_COMMAND,
              tool_runner: Callable[..., Any] = subprocess.run,
              acquire: Optional[Callable[..., Any]] = None,
              ensure: Callable[..., bool] = ensure_commit,
              timeout: float = TOOL_TIMEOUT,
              window_wait: Optional[float] = None,
              workers: int = WORKERS) -> Dict[str, Any]:
    """Measure one train: prepare outside the grant, take one targeted window
    grant for the principal :data:`PRINCIPAL`, run the tool once under it, write
    the receipt, record the verdicts. Returns the receipt.

    Preparation (the checkout's own dependency install, claunch-zi78r) runs
    first, without a grant, when the checkout's tool answers ``--prepare``; the
    measurement then reuses that worktree. A preparation that fails leaves the
    grant untaken."""
    from . import test_window

    train = store.train(tid)
    if train is None:
        raise ValueError(f"unknown train {tid}")
    Path(scratch).mkdir(parents=True, exist_ok=True)
    started = time.time()
    # The tool merges onto ``base``: the same base the candidates were judged
    # against, and the one the receipt names with each verdict (claunch-vbict).
    receipt: Dict[str, Any] = {"train": tid, "repo": train["repo"], "checkout": train["checkout"],
                               "base": train["base"],
                               "members": train["members"],
                               "started": started,
                               # claunch-pe24z criterion 3: the receipt says how
                               # many trains measured at once, so a later red can
                               # be read against the load it was measured under.
                               "concurrent": len(store.running())}
    missing = [m["tip"] for m in train["members"]
               if not ensure(train["checkout"], m["tip"], m.get("branch") or "")]
    grant = None
    tool_started: Optional[float] = None
    train_scratch = str(Path(scratch) / f"train-{tid}")
    if missing:
        result = {"exit": 2, "output": "merge-train: cannot resolve " + " ".join(missing)}
    else:
        # claunch-zi78r: the installation is not a test run, so it happens
        # before the grant is asked for. A train that held the grant through
        # ``npm ci`` kept every other targeted run of the machine waiting for
        # an install (measured: 33 of 48 held minutes on train
        # 20261130-060626-3c2b7f). A tool without the mode keeps the old order.
        prep: Optional[Dict[str, Any]] = None
        tips = [m["tip"] for m in train["members"]]
        if supports_prepare(train["checkout"]):
            prep_started = time.time()
            prep = run_tool(prepare_argv(command, train["base"], tips, scratch=train_scratch),
                            cwd=train["checkout"], env=prepare_env(session=train_session(tid)),
                            timeout=timeout, runner=tool_runner)
            receipt["prepare"] = {"exit": prep["exit"],
                                  "seconds": round(time.time() - prep_started, 3),
                                  "output_head": (prep["output"] or "")[:RECEIPT_HEAD]}
            receipt["prepare_seconds"] = receipt["prepare"]["seconds"]
        if prep is not None and prep["exit"] != 0:
            # Nothing was measured, so the grant was never taken: the members
            # go back to the queue and the repository is not starved.
            result = {"exit": prep["exit"] if prep["exit"] > 0 else 2,
                      "output": "merge-train: preparation failed\n" + (prep["output"] or "")}
        else:
            env = tool_env(session=train_session(tid))
            env[test_window.WINDOW_REQUESTED_BY_ENV] = PRINCIPAL
            wait = timeout if window_wait is None else window_wait
            if supports_window_env(train["checkout"]):
                # claunch-i5bqz.19.1: no train-wide grant. Each prefix's own
                # ``changed_tests`` asks the window for its request, at the
                # train's priority and width, so a prefix is a request with a
                # measuring ref (its merge commit) that the pool can take. The
                # one-train-per-repo rule is the clock's (``pick``), not the
                # grant's.
                # An inherited grant would be taken by the inner run as its own
                # (no queue entry, no ref): the window identity is dropped.
                env = prepare_env(session=train_session(tid))
                env[test_window.WINDOW_REQUESTED_BY_ENV] = PRINCIPAL
                env[test_window.WINDOW_PRIORITY_ENV] = str(PRIORITY)
                env[test_window.WINDOW_WAIT_ENV] = str(wait)
                env[test_window.WINDOW_MAX_WORKERS_ENV] = str(max(1, int(workers)))
                receipt["grants"] = {"mode": "per-prefix", "priority": PRIORITY,
                                     "workers": max(1, int(workers)), "wait": wait}
                argv = train_argv(command, train["base"], tips, scratch=train_scratch)
                receipt["argv"] = argv
                tool_started = time.time()
                result = run_tool(argv, cwd=train["checkout"], env=env,
                                  timeout=timeout + wait * max(1, len(tips)),
                                  runner=tool_runner)
            else:
                try:
                    grant = (acquire or test_window.acquire)(
                        test_window.TARGETED, label=f"merge-train {tid}", session=None,
                        wait=wait, priority=PRIORITY, workers=max(1, int(workers)))
                except test_window.WindowUnavailable as exc:
                    result = {"exit": 2, "output": f"merge-train: no window grant: {exc}"}
                else:
                    env = grant.child_env(env)
                    # The tool runs several pytest processes; none of them owns the result.
                    env.pop(test_window.WINDOW_REPORT_ENV, None)
                    receipt["grant"] = {"id": grant.grant_id, "advisory_n": grant.advisory_n,
                                        "wait_seconds": grant.wait_seconds}
                    receipt["grants"] = {"mode": "train-wide"}
                    argv = train_argv(command, train["base"], tips, scratch=train_scratch)
                    receipt["argv"] = argv
                    tool_started = time.time()
                    try:
                        result = run_tool(argv, cwd=train["checkout"], env=env, timeout=timeout,
                                          runner=tool_runner)
                    finally:
                        grant.release()
    # claunch-cg39l (s7431 review): three intervals, each named for what it
    # measures. ``wait_seconds`` is the dwell between the train's creation and
    # the tool's start -- the window queue plus anything else -- and
    # ``tool_seconds`` is the measurement itself, which is the value a stuck
    # train is judged on. ``duration_seconds`` is their sum, from the train's
    # creation to the receipt.
    created = float(train.get("created") or started)
    finished = time.time()
    receipt["tool_ran"] = tool_started is not None
    receipt["wait_seconds"] = round((tool_started or finished) - created, 3)
    receipt["tool_seconds"] = (round(finished - tool_started, 3)
                               if tool_started is not None else None)
    receipt["duration_seconds"] = round(finished - created, 3)
    # claunch-o1icw: the stored output keeps both ends, names the failure, and
    # says what was cut. A tail only copy lost a failing prefix's name whenever
    # the failure was printed before the verdicts at the end.
    parsed = parse_lines(result["output"])
    if isinstance(receipt.get("grants"), dict):
        receipt["grants"]["prefixes"] = parse_window_lines(result["output"])
    _kept, kept_meta = keep_output(result["output"], RECEIPT_HEAD, RECEIPT_TAIL)
    receipt.update(exit=result["exit"], lines=parsed,
                   output_head=(result["output"] or "")[:RECEIPT_HEAD],
                   output_tail=(result["output"] or "")[-RECEIPT_TAIL:],
                   output_kept=kept_meta,
                   failed=failing_lines(result["output"]),
                   red_prefixes=[line["n"] for line in parsed
                                 if classify_line(line) == RED],
                   finished=time.time())
    path = receipt_path(scratch, tid)
    path.write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    store.finish(tid, result["exit"], result["output"], receipt=str(path))
    return receipt


def recover(store: Store, train: Dict[str, Any], scratch: str) -> str:
    """A running train whose runner is gone (daemon restart, crash): apply its
    receipt if the runner wrote one, else put its members back in the queue.
    The train is recomputed from the landing rows and the target's tip, so a
    lost run costs a re-measurement and nothing else (DESIGN §3.5)."""
    path = receipt_path(scratch, train["id"])
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        body = None
    if body and "exit" in body:
        output = "\n".join(f"train: {l['n']} {l['ref'] or '-'} -> {l['tree'] or '-'} exit {l['exit']}"
                           for l in body.get("lines") or [])
        store.finish(train["id"], int(body["exit"]), output, receipt=str(path),
                     detail="applied from the receipt after the runner was gone")
        return "applied"
    store.cancel(train["id"], "runner interrupted; no receipt")
    return "requeued"
