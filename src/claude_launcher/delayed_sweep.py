"""Durable, per-merge verification jobs, independent of a leader's round.

The test-window queue is transient resource arbitration. This SQLite queue
keeps the work, immutable refs, attempts and verdicts across restarts.
A failed sweep is reported to the leader, which opens a fix issue; it stops no merge.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

#: Runner-reported retries a job gets before it is parked as ``stuck``. Each
#: one waits twice as long as the last (60 s, 120 s, ... up to RETRY_MAX_DELAY).
#: Without a limit a deterministic failure -- a basetemp the sweep cannot clear,
#: a command the checkout cannot run -- retried every minute for days and, being
#: the oldest rows, was claimed ahead of every queued job (claunch-ersj2).
RETRY_LIMIT = 6
RETRY_BASE_DELAY = 60.0
RETRY_MAX_DELAY = 3600.0
#: What ``run_one`` reads from a job's sweep script. ``default_command`` builds
#: the command of a job that has none of its own (``--command``).
TOOL_NAMES = ("cmd_run", "receipt_path", "is_green")
#: A repository's delayed sweep is its own ``tools/sweep.py`` (claunch-jkrxm).
#: A job whose script is missing, or present but unusable, ends ``skipped`` --
#: no sweep ran, counted as passed like any skip -- and its ``detail`` starts
#: with one of these, followed by the job's ``tool`` path (and, when unusable,
#: the error). :func:`script_skip` reads them back; nothing else is written
#: with these words, so the two causes are told apart from every other skip.
SCRIPT_MISSING = "sweep script missing"
SCRIPT_UNUSABLE = "sweep script unusable"
#: A job's kind (claunch-8nhve). ``sweep`` runs the repository's
#: ``tools/sweep.py``; ``command`` runs one shell command in a checkout of the
#: job's commit and takes its exit code as the verdict: 0 passed, anything
#: else failed. A ``command`` job never ends ``skipped`` -- nothing is
#: counted as passed without the command having passed -- and is never
#: batched: each merge's command answers for that merge.
KIND_SWEEP = "sweep"
KIND_COMMAND = "command"
KINDS = (KIND_SWEEP, KIND_COMMAND)
#: A command job's timeout when it names none: the engine build's
#: (``milestone.build``).
COMMAND_TIMEOUT = 4 * 3600
#: The board record a failed command job writes on its issue.
DEFERRED_FAILED = "DEFERRED FAILED"
#: How many trailing lines of a failed command's output go in ``detail``.
COMMAND_TAIL = 20
#: A command job whose long-lived checkout is busy (another job holds its
#: lock) or dirty (uncommitted changes) goes back to wait this long. These
#: waits are not attempts: they never count toward RETRY_LIMIT -- an hour's
#: build in the checkout would otherwise park every job behind it ``stuck``.
CHECKOUT_WAIT = 60.0
CHECKOUT_BUSY = "checkout busy"
CHECKOUT_DIRTY = "checkout dirty"
#: A checkout dirty this long is told to the job's owner, once per wait.
DIRTY_NOTICE_AFTER = 1800.0


class ToolUnusable(ValueError):
    """The job's sweep script cannot be imported or lacks a name ``run_one`` uses.

    The message is the error alone; the path is the job's ``tool``."""


def tool_names(command):
    return TOOL_NAMES if command else ("default_command", *TOOL_NAMES)


def _missing_text(missing):
    return (f"does not define {', '.join(missing)} (default_command is not needed with "
            "--command <test command>)")


def script_skip_detail(path, error=None):
    """The ``detail`` of a job skipped for its script: missing when ``error`` is None."""
    return f"{SCRIPT_MISSING}: {path}" if error is None else f"{SCRIPT_UNUSABLE}: {path}: {error}"


def script_skip(row):
    """``{"kind": "missing"|"unusable", "path", "error"}`` when ``row`` was
    skipped because of its sweep script, else None."""
    if not row or row.get("status") != "skipped":
        return None
    detail, tool = row.get("detail") or "", row.get("tool") or ""
    if detail == f"{SCRIPT_MISSING}: {tool}":
        return {"kind": "missing", "path": tool, "error": ""}
    head = f"{SCRIPT_UNUSABLE}: {tool}: "
    if detail.startswith(head):
        return {"kind": "unusable", "path": tool, "error": detail[len(head):]}
    return None


def tool_warning(path, command=None):
    """An early warning, at enqueue, that the runner will find the script unusable.

    Advisory only: the enqueue goes ahead whatever this says, and the runner's
    :func:`load_tool` is the check that decides. The module's top level is not
    executed here -- a script that ends in ``raise SystemExit(main(sys.argv[1:]))``
    would exit the enqueuing process (claunch-gc3ry). The source is parsed and
    the names bound at module level are compared with ``tool_names``. A star
    import or a module-level ``__getattr__`` makes the names unknown, so neither
    warns (the gds6 script serves ``cmd_run`` and the rest through
    ``__getattr__``). A missing file is no warning either: that job is skipped."""
    import ast
    path = Path(path)
    if not path.is_file():
        return None
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, ValueError) as exc:
        return f"sweep script {path} cannot be read: {exc!r}"
    bound, stack = set(), list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    return None
                bound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in getattr(node, "targets", None) or [node.target]:
                bound.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
        else:  # if/try/with/for blocks at module level bind module names too
            stack.extend(child for child in ast.iter_child_nodes(node)
                         if isinstance(child, (ast.stmt, ast.excepthandler)))
    if "__getattr__" in bound:
        return None
    missing = [name for name in tool_names(command) if name not in bound]
    if missing:
        return (f"sweep script {path} {_missing_text(missing)}; the runner will skip this "
                "repository's sweeps until it does")
    return None


def load_tool(path, command=None):
    """Import the job's sweep script and check the names ``run_one`` uses.

    Anything the module body raises is reported, ``SystemExit`` included: a
    shim that parses ``sys.argv`` at import exits 2 on the runner's arguments,
    and before claunch-gc3ry that exit left the runner without a verdict six
    times over, each recorded only as ``runner interrupted``."""
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location("queued_sweep", path)
        if spec is None:
            raise ImportError("not a Python module path")
        sweep = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sweep)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 -- SystemExit from the module body is the case
        raise ToolUnusable(f"import failed: {exc!r}") from None
    missing = [name for name in tool_names(command) if not hasattr(sweep, name)]
    if missing:
        raise ToolUnusable(_missing_text(missing))
    return sweep


#: Same-SHA remeasures a leader may ask for on a failed job (``remeasure``).
REMEASURE_LIMIT = 1
#: A runner that sees its sweep fail measures the same SHA once more before the
#: failure is reported (``finish(auto_remeasure=True)``). Over the queue's
#: history most failures named a test that failed again on other SHAs; a pass
#: the second time is recorded as intermittent. A second failure stays
#: ``failed`` and is notified: the leader opens a fix issue and a worker repairs
#: it like any other work. Nothing pauses the repository (claunch-xavjh.4).
AUTO_REMEASURE_LIMIT = 1
#: What ``repair`` and ``release`` answer since regression pauses were removed.
PAUSES_REMOVED = ("regression pauses were removed (claunch-xavjh.4): a failed sweep no longer "
                  "stops merges; open a fix issue for the failed job instead")
#: Merges one sweep covers, and how long the oldest queued merge waits for company
#: before it is swept alone. Checkpoints are cumulative (A, A+B, A+B+C), so the
#: newest one in a batch is the tree that contains all of them: one sweep answers
#: for the batch, and a failure is narrowed afterwards with ``unbatch``.
BATCH_SIZE = 5
BATCH_SETTLE = 300.0
#: Whether the daemon Clock unbatches a failed or stuck batch tip by itself.
#: Off by default (claunch-4s5l6): a failed sweep leaves its covered merges
#: for the leader to release with ``unbatch`` when narrowing the cause needs it.
AUTO_UNBATCH = False
#: Bounds on the waiting queue (claunch-flg0f.2). A post-merge sweep is worth
#: running for the tip it verifies, and that value falls as the tip ages: on
#: 2026-11-25 one queue held 112 waiting jobs, none ever started, the oldest
#: 50.6 hours. The operator's rule is to keep a narrow path and cut the rest,
#: with a reason, so the queue says why a merge was not swept instead of
#: listing merges that never will be. Two bounds, both per repository:
#:   ``QUEUE_MAX`` waiting background jobs kept -- the newest win, the rest
#:   are cancelled as past the cap;
#:   ``QUEUE_MAX_AGE`` seconds a job may wait before it is dropped instead of
#:   run.
#: A repair row (``priority >= 0``) is an operator's ask and is never dropped
#: by either bound. ``0`` turns one bound off; ``delayed_sweep_queue_max`` and
#: ``delayed_sweep_max_age`` are the settings (store.DAEMON_DEFAULTS).
QUEUE_MAX = 20
QUEUE_MAX_AGE = 24 * 3600.0


def queue_policy(cfg=None):
    """``(keep, max_age)`` -- how many waiting background sweeps a repository
    keeps, and how long one may wait -- or None when both bounds are off.

    ``delayed_sweep_queue_max`` 0 turns the cap off and ``delayed_sweep_max_age``
    0 the age bound (claunch-flg0f.2). Unreadable values leave the queue
    unbounded: a typo in the settings must not start cancelling work."""
    from . import store

    cfg = store.daemon_config() if cfg is None else cfg
    try:
        keep = int(cfg.get("delayed_sweep_queue_max", QUEUE_MAX) or 0)
        age = float(cfg.get("delayed_sweep_max_age", QUEUE_MAX_AGE) or 0)
    except (TypeError, ValueError):
        return None
    keep, age = max(0, keep), max(0.0, age)
    return (keep, age) if keep or age else None


def auto_unbatch_policy(cfg=None):
    """Whether the daemon unbatches failed or stuck tips by itself.

    ``delayed_sweep_auto_unbatch`` defaults to :data:`AUTO_UNBATCH` (False):
    a failed sweep leaves its covered merges for the leader's manual
    ``unbatch``. An unreadable value stays off."""
    from . import store

    cfg = store.daemon_config() if cfg is None else cfg
    value = cfg.get("delayed_sweep_auto_unbatch", AUTO_UNBATCH)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


#: A background job (priority < 0) is claimed when the window has room for it:
#: lane B has a free worker, or -- while the worker lanes are off -- the window
#: has no holder and no waiter (claunch-flg0f.2). It used to be claimed only on
#: a window with no holder and no waiter at all (claunch-xavjh.2), which a
#: machine that always runs targeted tests never gives: no sweep started in
#: 50 hours. Its grant is still held to lane B, so targeted runs keep lanes A
#: and C beside it.
#: Results the originating session is told about.
NOTIFIED = ("passed", "failed", "stuck", "skipped")
#: A person's verdict from the test window (claunch-az237.8, d3): ``skip`` ends
#: the job ``skipped`` -- counted as passed, marked as not measured -- and
#: ``reject`` ends it ``failed`` with no automatic remeasure.
VERDICT_STATUSES = ("passed", "failed", "skipped")
#: The post-landing browser run (claunch-rq1x6). After a job's sweep reaches a
#: verdict, the runner runs ``tools/browser_job.py --post-landing`` once on the
#: same checkout: every harness once, no base, no repeat, no retry, under the
#: tool's wall-clock budget. Its result is recorded beside the sweep's and
#: changes none of the sweep's statuses. Only ``regressed`` (a harness that
#: passed when last measured post-landing on an ancestor, fails now, and the
#: tool's recheck confirmed it) and ``persistent`` (a harness that failed
#: without a confirmed regression in 3 of its last 5 measured runs,
#: claunch-1u6u6.4) are notified; ``unstable`` (a pass-to-fail the recheck did
#: not confirm, claunch-1u6u6.2) is recorded only.
BROWSER_TOOL = "tools/browser_job.py"
BROWSER_RESULTS = ("ok", "baseline", "regressed", "persistent", "unstable",
                   "cannot_tell", "skipped")
BROWSER_NOTIFIED = ("regressed", "persistent")
#: The tool's wait for a window no sweep holds before it asks for its grant
#: (``--idle-wait-s`` default, claunch-1u6u6.3); the two limits below add it.
BROWSER_IDLE_WAIT = 1800
#: A ``running`` browser run older than this is taken as dead (its runner was
#: killed after the sweep's verdict): the tool's idle wait and own budget plus
#: room to start.
BROWSER_STALE = BROWSER_IDLE_WAIT + 3600 + 900
#: The hard stop on the tool process, beyond its idle wait and own budget.
BROWSER_PROCESS_LIMIT = BROWSER_IDLE_WAIT + 3600 + 600
#: Statuses a job can be in while it still waits for a verdict.
UNDECIDED = ("queued", "retry", "running")

#: Statuses a batch tip can be in while it still owes an answer. A job whose
#: ``covered_by`` names one of these has not reached a verdict either -- the
#: tip answers for it later -- so the session that enqueued it still waits on
#: it and its header line must not drop it (claunch-h1gi4 review, finding 2).
TIP_UNDECIDED = ("pending", "queued", "retry", "running")


def retry_delay(failures):
    return min(RETRY_BASE_DELAY * 2 ** max(0, failures - 1), RETRY_MAX_DELAY)


def group_alive(pgid):
    """Whether a process group ``pgid`` still has a member (POSIX; False elsewhere).

    A group nobody may signal counts as alive, as ``pid_alive`` does for a pid."""
    if os.name == "nt" or not pgid or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def stop_runner(pid):
    """End a job's runner and everything under it (claunch-h1gi4).

    The runner leads its own process group (``spawn_runner`` starts it with
    ``start_new_session=True``), and the sweep's pytest tree inherits that
    group, so one signal to the group ends the whole run -- what
    ``Queue.cancel`` deliberately does not do ("A running runner is left to
    finish"). POSIX sends SIGTERM first and SIGKILL after
    :data:`STOP_GRACE` for whatever is left; Windows has no group id, so
    ``taskkill /T`` walks the tree.

    Two conditions have to hold before the group is signalled, and both are
    the probes ``Queue.claim`` already uses to decide a job is still running:
    the pid leads its own group (``os.getpgid(pid) == pid``), or the group it
    leads still has members. A runner that died without reporting leaves the
    second true -- its pytest tree is still sweeping -- and that is exactly
    the case this has to end.

    A pid is not a durable name, so a recycled pid that happens to lead its
    own group is still indistinguishable from the runner's. That race is
    bounded by the same thing that bounds it for ``claim``: the row is
    cancelled first, so nothing here runs except at this route's request.

    Returns the pid it signalled, or 0 when there was nothing to end.
    """
    pid = int(pid)
    if pid <= 0:
        return 0
    if os.name == "nt":  # pragma: no cover - windows
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
        return pid
    if not _leads_own_group(pid) and not group_alive(pid):
        return 0
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return 0
    deadline = time.monotonic() + STOP_GRACE
    while time.monotonic() < deadline:
        if not group_alive(pid):
            return pid
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    return pid


def _leads_own_group(pid):
    """Whether ``pid`` is alive and is its own process group's leader."""
    try:
        return os.getpgid(pid) == pid
    except (ProcessLookupError, PermissionError, OSError):
        return False


#: A stopped runner's grace before SIGKILL (POSIX), in seconds.
STOP_GRACE = 5.0


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], encoding="utf-8", errors="replace"
    ).strip()


def default_database():
    from .daemon import paths
    return paths.base_home() / "daemon" / "delayed-sweeps.sqlite3"


#: The queue file's schema generation, kept in SQLite's ``user_version``. A
#: file already at this version is opened with reads only: the ``CREATE`` and
#: ``ALTER`` block below runs for a fresh or an older file, never for one that
#: has been migrated. Without it every ``Queue()`` took a write transaction,
#: and the web API builds one per request — a poll that landed behind a slow
#: writer waited for the lock and failed with ``database is locked``
#: (claunch-flg0f.1).
SCHEMA_VERSION = 2


class Queue:
    def __init__(self, database=None):
        self.database = Path(database or default_database())
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
                return
            self._migrate(db)

    def _migrate(self, db):
        """Create the tables and add the columns a newer queue needs, once."""
        db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL, common TEXT NOT NULL,
                    sha TEXT NOT NULL, ref TEXT NOT NULL, issue TEXT NOT NULL,
                    owner TEXT NOT NULL, tool TEXT NOT NULL, python TEXT NOT NULL, command TEXT,
                    origin TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT -1,
                    created REAL NOT NULL, available REAL NOT NULL DEFAULT 0,
                    pid INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    receipt TEXT, detail TEXT NOT NULL DEFAULT '',
                    notified INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
                    remeasures INTEGER NOT NULL DEFAULT 0, history TEXT NOT NULL DEFAULT '[]',
                    generation INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(common, sha)
                );
                -- Read-only since claunch-xavjh.4: no path writes a pause any more;
                -- the table stays so ``status`` still shows a queue file's old rows.
                CREATE TABLE IF NOT EXISTS pauses (
                    common TEXT PRIMARY KEY, job TEXT NOT NULL,
                    repair_issue TEXT, cleared_sha TEXT
                );
            """)
        # Preserve pre-release queue files without inventing their origin.
        db.execute("BEGIN IMMEDIATE")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
        if "origin" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN origin TEXT NOT NULL DEFAULT '{}'")
        if "failures" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")
        if "remeasures" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN remeasures INTEGER NOT NULL DEFAULT 0")
        if "history" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN history TEXT NOT NULL DEFAULT '[]'")
        # ``generation`` is kept for queue files written before the watching
        # session was removed (claunch-4s5l6); new rows stay at 0.
        if "generation" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
        # Batching: ``covered_by`` names the tip job whose sweep answers for this
        # merge; ``formed`` marks a job that left the batching pool (a batch tip,
        # or a job swept alone); ``child`` is the old watching session column,
        # kept for old rows (claunch-4s5l6); ``bisect_of`` is the failed tip a
        # member is swept alone to narrow.
        # ``promoted``: kept for old rows; a claim no longer promotes a
        # background job (claunch-xavjh.2), so new claims write 0.
        # ``started``: when the current attempt's runner was started, so
        # the session's sweep line can say how long the sweep has run
        # rather than how long the merge has been queued (claunch-h1gi4).
        for name, ddl in (("covered_by", "TEXT"), ("formed", "INTEGER NOT NULL DEFAULT 0"),
                          ("child", "TEXT NOT NULL DEFAULT ''"), ("bisect_of", "TEXT"),
                          ("promoted", "INTEGER NOT NULL DEFAULT 0"),
                          ("started", "REAL NOT NULL DEFAULT 0"),
                          # The post-landing browser run (claunch-rq1x6):
                          # '' (not run), 'running', or one of BROWSER_RESULTS.
                          ("browser", "TEXT NOT NULL DEFAULT ''"),
                          ("browser_receipt", "TEXT"),
                          ("browser_detail", "TEXT NOT NULL DEFAULT ''"),
                          ("browser_started", "REAL NOT NULL DEFAULT 0"),
                          ("browser_notified", "INTEGER NOT NULL DEFAULT 1"),
                          # Version 2 (claunch-8nhve): the job's kind, a
                          # command job's timeout in seconds (0: COMMAND_TIMEOUT)
                          # and the long-lived checkout it runs in ('' : a
                          # temporary worktree of its ref).
                          ("kind", "TEXT NOT NULL DEFAULT 'sweep'"),
                          ("timeout", "INTEGER NOT NULL DEFAULT 0"),
                          ("checkout", "TEXT NOT NULL DEFAULT ''"),
                          # When the job's checkout was first found dirty in
                          # its current wait (0: not waiting on it), and
                          # whether the owner was told (DIRTY_NOTICE_AFTER).
                          ("dirty_since", "REAL NOT NULL DEFAULT 0"),
                          ("dirty_notified", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {ddl}")
        db.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(str(self.database), timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def common(repo):
        return os.path.normcase(str(Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()))

    def enqueue(self, repo, sha, issue, owner, tool, command=None):
        from . import config
        from .daemon import paths
        repo = str(Path(repo).resolve())
        common = self.common(repo)
        commit = git(repo, "rev-parse", f"{sha}^{{commit}}")
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or commit != sha:
            raise ValueError("enqueue requires a full merge SHA")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner):
            raise ValueError("invalid owner session")
        if len(git(repo, "show", "-s", "--format=%P", sha).split()) != 2:
            raise ValueError("verification checkpoint must be a two-parent merge")
        tool = Path(tool).resolve()
        warning = tool_warning(tool, command)
        ident = hashlib.sha256((common + ":" + sha).encode()).hexdigest()[:24]
        ref = f"refs/heads/delayed-sweep/{owner}/{sha}"
        origin = json.dumps({"instance": paths.instance(),
                             "home": str(config.launcher_home().resolve()),
                             "base": str(paths.base_home().resolve()),
                             "scratch": str(paths.session_scratch_dir(owner).resolve())})
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Every ordering here is by ``created``. The wall clock can step back
            # (VM time sync), which would put a later enqueue ahead of earlier ones
            # and change which merge a batch ends on; never stamp below the newest.
            newest = db.execute("SELECT MAX(created) FROM jobs").fetchone()[0] or 0
            db.execute("INSERT OR IGNORE INTO jobs "
                       "(id,repo,common,sha,ref,issue,owner,tool,python,command,origin,status,created) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?)",
                       (ident, repo, common, sha, ref, issue, owner,
                        str(tool), sys.executable, command, origin,
                        max(time.time(), newest)))
            got = db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
            if got is None:
                # UNIQUE(common, sha) kept another kind's job of this commit.
                other = db.execute("SELECT id,kind FROM jobs WHERE common=? AND sha=?",
                                   (common, sha)).fetchone()
                raise ValueError(f"{sha[:12]} already has a {other['kind'] if other else 'other'} "
                                 f"job ({other['id'] if other else '?'}); one job per commit")
            row = dict(got)
            if row["issue"] != issue:
                raise ValueError("the merge already belongs to a different verification issue")
        self.prepare(ident)
        if not Path(row["tool"]).is_file():
            # The repository defines no sweep: recorded and skipped, never
            # refused -- the leader enqueues after every merge and reads a
            # refusal as a merge left unrecorded (claunch-jkrxm).
            self.skip_for_script(ident, script_skip_detail(row["tool"]), "queued")
        row = self.get(ident)
        return {**row, "tool_warning": warning} if warning else row

    def enqueue_command(self, repo, sha, issue, owner, command, timeout=0, checkout=""):
        """Queue a ``command`` job for the merge ``sha`` (claunch-8nhve).

        The same checks as :meth:`enqueue` -- a full SHA of a two-parent merge,
        an owner session -- and the same immutable ref; no sweep script is
        read. ``command`` runs through the shell in ``checkout`` (a long-lived
        checkout, detached at ``sha`` for the run) or, when empty, in a
        temporary worktree of the ref. One job per commit: a commit that
        already has a job of another kind is refused, never shared. An
        enqueue of the same commit and command again returns the job."""
        from . import config
        from .daemon import paths
        command = str(command or "").strip()
        if not command:
            raise ValueError("a command job needs a command")
        timeout = int(timeout or 0)
        if timeout < 0:
            raise ValueError("timeout must not be negative")
        repo = str(Path(repo).resolve())
        common = self.common(repo)
        commit = git(repo, "rev-parse", f"{sha}^{{commit}}")
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or commit != sha:
            raise ValueError("enqueue requires a full merge SHA")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner or ""):
            raise ValueError("invalid owner session")
        if len(git(repo, "show", "-s", "--format=%P", sha).split()) != 2:
            raise ValueError("verification checkpoint must be a two-parent merge")
        checkout = str(Path(checkout).resolve()) if checkout else ""
        ident = hashlib.sha256((common + ":" + sha + ":command:" + command).encode()).hexdigest()[:24]
        ref = f"refs/heads/delayed-sweep/{owner}/{sha}"
        origin = json.dumps({"instance": paths.instance(),
                             "home": str(config.launcher_home().resolve()),
                             "base": str(paths.base_home().resolve()),
                             "scratch": str(paths.session_scratch_dir(owner).resolve())})
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            other = db.execute("SELECT id,kind FROM jobs WHERE common=? AND sha=? AND id<>?",
                               (common, sha, ident)).fetchone()
            if other is not None:
                raise ValueError(f"{sha[:12]} already has a {other['kind']} job ({other['id']}); "
                                 "one job per commit")
            newest = db.execute("SELECT MAX(created) FROM jobs").fetchone()[0] or 0
            db.execute("INSERT OR IGNORE INTO jobs "
                       "(id,repo,common,sha,ref,issue,owner,tool,python,command,origin,status,created,"
                       "kind,timeout,checkout) "
                       "VALUES (?,?,?,?,?,?,?,'',?,?,?,'pending',?,?,?,?)",
                       (ident, repo, common, sha, ref, issue, owner, sys.executable, command,
                        origin, max(time.time(), newest), KIND_COMMAND, timeout, checkout))
            row = dict(db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone())
            if row["issue"] != issue:
                raise ValueError("the merge already belongs to a different verification issue")
        self.prepare(ident)
        return self.get(ident)

    def command_jobs(self, repo):
        """The ``command`` jobs of ``repo``'s repository, oldest first."""
        common = self.common(repo)
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM jobs WHERE common=? AND kind=? ORDER BY created,rowid",
                (common, KIND_COMMAND))]

    def unresolved_failures(self, repo, head):
        """Failed ``command`` jobs on ``head``'s history that nothing cleared.

        A failure is cleared by a ``passed`` command job of the same command
        on a descendant of its commit that ``head`` also contains (a pass on
        another branch clears nothing here), or by a person withdrawing it
        (``cancel --failed``, which leaves it ``cancelled``). ``stuck`` and
        ``cancelled`` jobs have no failed verdict and hold nothing."""
        jobs = self.command_jobs(repo)
        passed = [j for j in jobs if j["status"] == "passed"]
        out = []
        for job in jobs:
            if job["status"] != "failed" or not self.contains(repo, job["sha"], head):
                continue
            if any(p["command"] == job["command"] and self.contains(repo, job["sha"], p["sha"])
                   and self.contains(repo, p["sha"], head) for p in passed):
                continue
            out.append(job)
        return out

    def skip_for_script(self, ident, detail, current):
        """End a ``current``-status job ``skipped`` because of its sweep script.

        Same ending as a person's ``skip`` (``finish``): counted as passed,
        the merges a batch tip covers share it. No session is told
        (``notified=1``): the leader's web view shows the warning bar instead,
        and a notice per merge would repeat it (claunch-jkrxm)."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            done = db.execute(
                "UPDATE jobs SET status='skipped',detail=?,receipt=NULL,pid=0,started=0,"
                "available=0,notified=1 WHERE id=? AND status=? AND kind='sweep'",
                (detail, ident, current)).rowcount
            if done:
                db.execute("UPDATE jobs SET status='skipped',detail=?,notified=1 "
                           "WHERE covered_by=? AND status='covered'",
                           (f"covered by {ident}", ident))
        return bool(done)

    def latest_verdict(self, common):
        """The newest job of the repository ``common`` that has ended (a
        verdict or ``stuck``), or None. One indexed read: the warning bar
        asks it (daemon/sweep_warning.py)."""
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE common=? AND kind='sweep' "
                "AND status IN ('passed','failed','skipped','stuck') "
                "ORDER BY created DESC, rowid DESC LIMIT 1", (common,)).fetchone()
        return dict(row) if row else None

    def prepare(self, ident):
        row = self.get(ident)
        # CAS: repeated enqueue may repair a crash between the DB and the ref.
        proc = subprocess.run(["git", "-C", row["repo"], "update-ref", row["ref"],
                               row["sha"], "0" * 40], capture_output=True)
        if proc.returncode and git(row["repo"], "rev-parse", row["ref"]) != row["sha"]:
            raise ValueError("verification checkpoint ref moved")
        with self.connect() as db:
            db.execute("UPDATE jobs SET status='queued' WHERE id=? AND status='pending'", (ident,))

    def get(self, ident):
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
            if row is None:
                raise ValueError("unknown verification job")
            return dict(row)

    def status(self, repo=None):
        common = self.common(repo) if repo else None
        with self.connect() as db:
            jobs = [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY created,rowid")
                    if common is None or r["common"] == common]
            pauses = [dict(r) for r in db.execute("SELECT * FROM pauses")
                      if common is None or r["common"] == common]
        return {"jobs": jobs, "pauses": pauses}

    def admit(self, repo, issue):
        """A failed sweep refuses no merge (claunch-xavjh.4).

        It used to pause the repository until a repair issue landed. A failed
        sweep is now a fix issue a worker takes like any other work, so the
        queue has nothing to refuse; the sync merge pause is the daemon's and
        is asked separately (``delayed_sweep_cli.admit``). Kept so callers
        that ask stay valid."""
        return None

    def repair(self, repo, job, issue):
        raise ValueError(PAUSES_REMOVED)

    def for_session(self, owner, limit=10):
        """This session's jobs that have not reached a verdict yet (claunch-h1gi4).

        The rows the session's header line shows: it enqueued the merge, so
        the sweep it waits on is its own. ``pid`` is the runner the daemon
        started, ``covered_by`` the batch tip that answers for a merge swept
        inside a batch, and ``child`` the old watcher column (empty for new
        rows since claunch-4s5l6). Read-only: it takes
        no lock the clock needs and reaps nothing.

        ``live`` is measured here rather than stored, because a runner can die
        without reporting and the row would keep its pid: the same two probes
        ``Queue.claim`` uses (``pid_alive`` for the runner itself,
        ``group_alive`` for a group still running after its reporter is gone).

        A ``covered`` job is included while the batch tip that answers for it
        has no verdict yet (claunch-h1gi4 review, finding 2). ``dispatch``
        moves a batch's non-tip merges to ``covered``, and until that was in
        the filter the session that enqueued one lost its row the moment its
        merge joined somebody else's batch -- the header said nothing while
        the merge was still unswept. The tip's own row is unaffected: it
        keeps counting them with ``covered``.
        """
        from .daemon.window import pid_alive

        if not owner:
            return []
        marks = ",".join("?" * len(UNDECIDED))
        tip_marks = ",".join("?" * len(TIP_UNDECIDED))
        with self.connect() as db:
            # ``rowid`` is selected explicitly: ``sqlite3.Row`` only exposes the
            # columns the query names, and the merge below orders the union of
            # the two queries by (created, rowid) so a line keeps the order the
            # merges were enqueued in whichever batch they landed in.
            rows = db.execute(
                "SELECT rowid AS rowid, * FROM jobs WHERE owner=? AND status IN (" + marks + ") "
                "ORDER BY created,rowid", (owner, *UNDECIDED)).fetchall()
            # The merges this session enqueued that a batch absorbed: they are
            # ``covered``, so the filter above drops them, and they belong on
            # this session's line for as long as the tip owes an answer.
            covered_rows = db.execute(
                "SELECT j.rowid AS rowid, j.* FROM jobs j JOIN jobs tip ON tip.id = j.covered_by "
                "WHERE j.owner=? AND j.status='covered' AND tip.status IN (" + tip_marks + ") "
                "ORDER BY j.created,j.rowid", (owner, *TIP_UNDECIDED)).fetchall()
            # The merges a batch tip answers for are ``covered`` rows, which the
            # filter above drops: count them from the table, not from what is
            # left, or every tip would claim it covers nobody.
            covered = {}
            for row in db.execute(
                    "SELECT covered_by, COUNT(*) AS n FROM jobs "
                    "WHERE covered_by IS NOT NULL AND covered_by<>'' GROUP BY covered_by"):
                covered[row["covered_by"]] = int(row["n"])
        out = []
        # One line per job the session waits on, in the order the merges were
        # enqueued. ``covered`` rows join the undecided ones rather than
        # following them, so the line reads in merge order whichever batch a
        # merge landed in.
        combined = sorted(list(rows) + list(covered_rows),
                          key=lambda r: (r["created"] or 0, r["rowid"]))
        for row in combined[:limit]:
            pid = int(row["pid"] or 0)
            own = pid and (pid_alive(pid) or group_alive(pid))
            batch_tip = row["status"] == "running" and covered.get(row["id"], 0) > 0
            out.append({
                "job": row["id"],
                "sha": (row["sha"] or "")[:12],
                "issue": row["issue"],
                "status": row["status"],
                "pid": pid,
                "live": bool(own),
                "attempts": int(row["attempts"] or 0),
                "created": row["created"],
                "started": float(row["started"] or 0),
                "available": row["available"],
                "covered": covered.get(row["id"], 0),
                "covered_by": row["covered_by"] or "",
                "batch_tip": batch_tip,
                "child": row["child"] or "",
                "detail": row["detail"] or "",
                "promoted": bool(row["promoted"]),
            })
        return out

    def stop(self, owner, job, reason):
        """End this session's sweep: cancel the row, then end its runner.

        The order is the point. ``cancel`` first, so ``Queue.claim``'s dead-runner
        path cannot start the same sweep again on the next tick while the
        process is still dying; then the process group goes. A job that
        already has a verdict is refused -- there is nothing left to stop and
        its result must stand.

        Only a job the session owns is touched: the caller passes the session
        it authenticated as, so this route cannot end another session's sweep.

        A ``covered`` member is refused too. Its line is on the session's
        header (``for_session`` includes it while the tip is undecided), but
        the runner to end is the tip's: whichever session owns the tip. So
        the refusal names that job, and the alternative when the member really
        should be swept on its own.

        A row claimed but not yet spawned (``running`` with ``pid=0``) has no
        process to signal. ``spawned`` reads the cancelled row and ends the
        runner it is about to record, so the cancel reaches it after all and
        the result says ``stopped_on_spawn`` (claunch-h1gi4.2).

        The pid is read *after* the cancel, not before it. ``spawned`` runs on
        another thread with its own connection and can take the write lock in
        the gap, recording a pid on a row this method is about to cancel; a
        pid read before the cancel would then name nothing while a live runner
        sat behind a cancelled row (review of claunch-h1gi4.2).
        """
        try:
            row = self.get(job) if job else None
        except ValueError:
            row = None
        if row is None:
            raise LookupError(f"unknown verification job {job}")
        if row["owner"] != owner:
            raise LookupError(f"job {job} is not this session's")
        if row["status"] in (*VERDICT_STATUSES, "cancelled"):
            raise ValueError(f"job already has a verdict: {row['status']}")
        if row["status"] == "covered":
            # The batch tip sweeps this merge; the row has no runner of its
            # own, and cancelling it here would drop it out of the tip's
            # verdict sweep (``finish`` only passes members still 'covered').
            # Point at the job that can actually be stopped instead. ``unbatch``
            # is not that job's alternative while it is live -- it only accepts
            # a failed, stuck or cancelled tip -- so the message says just what
            # works: end the tip.
            raise ValueError(
                f"job {job} is covered by the batch tip {row['covered_by']}; "
                f"that tip's sweep answers for this merge, so stop job {row['covered_by']} instead")
        self.cancel(job, reason or "stopped from the session header")
        # The row read at the top of this method is not the last word: its pid
        # is not used. ``spawned`` runs on another thread with its own
        # connection and can take the write lock between that read and the
        # cancel: it sees ``running``, records the pid and returns without
        # signalling, and the cancel lands on top. A pid taken from the early
        # read would then name nothing while a live runner sat behind a
        # cancelled row. So read it here, after the cancel -- both writers use
        # ``BEGIN IMMEDIATE``, so this read sees the pid if ``spawned`` won
        # that race, and 0 if the cancel won (``spawned`` then ends the runner
        # itself, which is the ``stopped_on_spawn`` case below).
        pid = int((self.get(job) or {}).get("pid") or 0)
        if pid <= 0:
            # ``claim`` wrote the row ``running`` with ``pid=0`` and ``spawned``
            # has not filled the pid yet. There is no process to signal *now*,
            # and without a mark the row would stay cancelled while the runner
            # comes up behind it: ``spawned`` writes ``WHERE status='running'``
            # (a no-op on a cancelled row) and ``finish`` returns early on one
            # (``if row["status"] == "cancelled": return``), so nothing would
            # ever end that runner. The cancel is recorded in ``detail`` and
            # ``spawned`` reads it the moment the pid arrives, ending the
            # runner it just started (claunch-h1gi4.2).
            return {"job": job, "pid": 0, "stopped": 0, "cancel": True,
                    "stopped_on_spawn": True}
        killed = stop_runner(pid)
        return {"job": job, "pid": pid, "stopped": killed, "cancel": True}

    #: Statuses the operator's Window page lists: a sweep running, or one
    #: still waiting to run (``covered`` members ride on their tip's line).
    OPERATOR_STATUSES = ("running", "pending", "queued", "retry")

    def operator_view(self, limit=50):
        """Every undecided job the operator can act on, any owner (claunch-xavjh.2).

        ``running`` first (the sweep holding the window), then the waiting
        ones in the order ``claim`` would take them: repairs ahead of
        background work, oldest first. ``covered`` counts the merges a tip
        answers for, so a cancelled tip's cost is visible before the click.
        """
        from .daemon.window import pid_alive
        marks = ",".join("?" * len(self.OPERATOR_STATUSES))
        with self.connect() as db:
            rows = db.execute(
                f"SELECT rowid,* FROM jobs WHERE status IN ({marks}) "
                "ORDER BY status<>'running', priority DESC, created, rowid",
                self.OPERATOR_STATUSES).fetchall()
            covered = {r["covered_by"]: int(r["n"]) for r in db.execute(
                "SELECT covered_by, COUNT(*) AS n FROM jobs WHERE status='covered' "
                "AND covered_by IS NOT NULL AND covered_by<>'' GROUP BY covered_by")}
        out = []
        for row in rows[:max(1, int(limit))]:
            # A waiting row may keep the pid of an earlier runner; it is not one.
            pid = int(row["pid"] or 0) if row["status"] == "running" else 0
            out.append({
                "job": row["id"],
                "sha": (row["sha"] or "")[:12],
                "owner": row["owner"],
                "issue": row["issue"],
                "status": row["status"],
                "priority": int(row["priority"]),
                "background": int(row["priority"]) < 0,
                "pid": pid,
                "live": bool(pid and (pid_alive(pid) or group_alive(pid))),
                "created": row["created"],
                "started": float(row["started"] or 0),
                "available": row["available"],
                "attempts": int(row["attempts"] or 0),
                "covered": covered.get(row["id"], 0),
                "detail": row["detail"] or "",
            })
        return {"jobs": out, "total": len(rows)}

    def operator_stop(self, job, reason, requeue=False):
        """The operator ends a sweep, any owner (claunch-xavjh.2).

        Same order as :meth:`stop`: the row is cancelled first so ``claim``
        cannot start it again while the process dies, then the runner's
        process group is ended (its window grant goes with it: the window
        reaps a holder whose pid is gone). With ``requeue`` the job goes back
        to the queue with fresh attempts, and as background work it waits for
        the next idle window; without it the job stays cancelled.

        A waiting job (no runner) is cancelled or left queued the same way.
        A job with a verdict, and a ``covered`` member (its tip answers for
        it), are refused as in :meth:`stop`. A runner still starting
        (``running`` with no pid yet) is refused for ``requeue``: the row
        would be queued while that runner goes on to report on it.
        """
        if not reason or not reason.strip():
            raise ValueError("stop requires a reason")
        try:
            row = self.get(job) if job else None
        except ValueError:
            row = None
        if row is None:
            raise LookupError(f"unknown verification job {job}")
        if row["status"] in (*VERDICT_STATUSES, "cancelled", "stuck"):
            raise ValueError(f"job has no sweep to stop: {row['status']}")
        if row["status"] == "covered":
            raise ValueError(
                f"job {job} is covered by the batch tip {row['covered_by']}; "
                f"stop job {row['covered_by']} instead")
        # Only a running row has a runner. A requeued row keeps the pid of the
        # runner it had (``requeue`` does not clear it), and that pid may name
        # a stranger by now: it is never signalled.
        was_running = row["status"] == "running"
        pid = int(row["pid"] or 0) if was_running else 0
        if requeue and was_running and pid <= 0:
            raise ValueError(f"job {job}'s runner is still starting; try again in a moment")
        self.cancel(job, reason.strip())
        # Same re-read as ``stop``: ``spawned`` can record a pid between the
        # read above and the cancel, and that runner is still this job's to
        # end. Only a row that was running has one -- a waiting row's stale
        # pid is never signalled.
        if was_running:
            pid = int((self.get(job) or {}).get("pid") or 0)
        killed = stop_runner(pid) if pid > 0 else 0
        if requeue:
            self.requeue(job)
        return {"job": job, "pid": pid, "stopped": killed, "requeued": bool(requeue),
                "status": self.get(job)["status"]}


    def dispatch(self, size=BATCH_SIZE, settle=BATCH_SETTLE, now=None):
        """Group queued background merges of one repository into batches.

        A group is ripe when it holds ``size`` merges or its oldest has waited
        ``settle`` seconds. The newest merge of a group becomes the batch tip
        (``formed``); the older merges it contains become ``covered`` by it and
        are not swept unless ``unbatch`` releases them. A merge the tip does not
        contain stays in the pool for a later batch. Repairs (priority >= 0)
        and retries are never batched. Returns the tips formed by this call."""
        now = time.time() if now is None else now
        tips = []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # A command job answers for its own merge only: never batched.
            rows = db.execute("SELECT * FROM jobs WHERE status='queued' AND formed=0 AND priority<0 "
                              "AND covered_by IS NULL AND kind='sweep' "
                              "ORDER BY created,rowid").fetchall()
            groups = {}
            for row in rows:
                groups.setdefault(row["common"], []).append(row)
            for common, group in groups.items():
                while group:
                    chunk = group[:size]
                    if len(chunk) < size and now - chunk[0]["created"] < settle:
                        break
                    tip = chunk[-1]
                    members = [r for r in chunk[:-1] if self.contains(tip["repo"], r["sha"], tip["sha"])]
                    for member in members:
                        db.execute("UPDATE jobs SET status='covered',covered_by=?,formed=1 WHERE id=?",
                                   (tip["id"], member["id"]))
                    db.execute("UPDATE jobs SET formed=1 WHERE id=?", (tip["id"],))
                    tips.append(tip["id"])
                    taken = {r["id"] for r in members} | {tip["id"]}
                    group = [r for r in group if r["id"] not in taken]
        return [self.get(t) for t in tips]

    def members(self, ident):
        """Jobs a batch tip answers for."""
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM jobs WHERE covered_by=? ORDER BY created,rowid", (ident,))]

    def unbatch(self, job):
        """Release the merges a failed, stuck or cancelled tip covered.

        Each becomes a queued job swept alone (``bisect_of`` records the tip),
        so the first one that fails is the merge that broke the batch. Off by
        default: the leader asks for it, and the daemon Clock does it by itself
        only when ``delayed_sweep_auto_unbatch`` is on (claunch-4s5l6)."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()
            if row is None:
                raise ValueError("unknown verification job")
            if row["status"] not in ("failed", "stuck", "cancelled"):
                raise ValueError(f"only a failed, stuck or cancelled tip is unbatched, not {row['status']}")
            freed = db.execute("UPDATE jobs SET status='queued',covered_by=NULL,bisect_of=?,available=0 "
                               "WHERE covered_by=? AND status='covered'", (job, job)).rowcount
        return {"job": job, "released": freed}

    def claim(self, *, background=True, batch=None):
        """Take the next job to run. ``batch`` is ``(size, settle)`` or None: with it,
        background jobs are grouped first and only formed batch tips run.

        ``background`` False (the window is busy) takes only a repair job
        (priority >= 0). A background job waits for an idle window however
        long it has waited (claunch-xavjh.2)."""
        from .daemon.window import pid_alive
        if batch:
            self.dispatch(*batch)
        for row in self.status()["jobs"]:
            if row["status"] == "pending":
                try:
                    self.prepare(row["id"])
                except (ValueError, OSError, subprocess.CalledProcessError) as exc:
                    self.finish(row["id"], "retry", detail=str(exc))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            background_running = False
            for row in db.execute("SELECT * FROM jobs WHERE status='running'").fetchall():
                # The runner leads its own process group (daemon ``spawn_runner``).
                # A runner gone while its group still has members is a sweep still
                # running without its reporter: retrying it now would run the same
                # sweep twice (claunch-6oxg6 D). It is retried once the group is gone.
                live = row["pid"] and (pid_alive(row["pid"]) or group_alive(row["pid"]))
                spawning = not row["pid"] and row["available"] > time.time()
                if live or spawning:
                    if row["priority"] >= 0:
                        return None
                    # A repair may join the window ahead of a waiting background
                    # runner. The window still prevents concurrent sweeps.
                    background_running = True
                    continue
                # A runner that died without reporting is a failed attempt like any
                # other: counted toward RETRY_LIMIT and backed off. Reset without
                # counting, a runner that cannot start at all (claunch-jakfg: the
                # daemon's PYTHON_GIL=0 killed it in preinit) was claimed again every
                # tick, 2239 times, and the job never reached ``stuck`` -- its
                # owner waited for a verdict that could not come.
                failures = row["failures"] + 1
                if failures >= RETRY_LIMIT:
                    db.execute("UPDATE jobs SET status='stuck',pid=0,available=0,notified=0,failures=?,"
                               "detail=? WHERE id=?",
                               (failures, f"no verdict after {failures} attempts; last: runner interrupted",
                                row["id"]))
                else:
                    db.execute("UPDATE jobs SET status='retry',pid=0,available=?,failures=?,"
                               "detail='runner interrupted' WHERE id=?",
                               (time.time() + retry_delay(failures), failures, row["id"]))
            row = db.execute("""SELECT j.* FROM jobs j
                WHERE j.status IN ('queued','retry') AND j.available<=?
                AND (j.priority>=0 OR ?)
                AND (j.formed=1 OR j.priority>=0 OR j.kind='command' OR ?)
                ORDER BY j.priority DESC,j.created,j.rowid LIMIT 1""",
                (time.time(), background and not background_running, not batch)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET status='running',pid=0,available=?,attempts=attempts+1,promoted=0 "
                       "WHERE id=?", (time.time() + 60, row["id"]))
            return {**dict(row), "promoted": 0}

    def progress(self, ident, text):
        """Say which shard a running job is on; the line the session header
        and the operator view already show as ``detail``."""
        with self.connect() as db:
            db.execute("UPDATE jobs SET detail=? WHERE id=? AND status='running'", (text, ident))

    def spawned(self, ident, pid):
        """Record the runner's pid, or end it at once if the job was cancelled.

        ``claim`` writes ``running`` with ``pid=0``; the runner is started here
        and its pid is only known now. A ``stop`` that lands in that gap finds
        no pid to signal, so it records the cancel and returns; the row is
        ``cancelled`` by the time this runs, the update below matches nothing,
        and without this the runner would sweep on with no row pointing at it
        (claunch-h1gi4.2).

        Returns whether the runner was ended because the job was gone.
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (ident,)).fetchone()
            if row is not None and row["status"] == "cancelled":
                cancelled = True
            else:
                db.execute("UPDATE jobs SET pid=?,started=? WHERE id=? AND status='running'",
                           (pid, time.time(), ident))
                cancelled = False
        if cancelled:
            # ``finish`` refuses a cancelled row by design, so the runner is
            # ended here and the cancel stands. ``stop_runner`` never raises.
            stop_runner(pid)
        return cancelled

    def finish(self, ident, status, receipt=None, detail="", auto_remeasure=False):
        if status not in (*VERDICT_STATUSES, "retry"):
            raise ValueError("invalid verification result")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
            if row is None:
                raise ValueError("unknown verification job")
            if row["status"] == "cancelled":
                return  # a runner finishing after an operator cancel keeps the cancel
            if status == "skipped" and row["kind"] == KIND_COMMAND:
                # Nothing passes a command job but its command (claunch-8nhve).
                raise ValueError("a command job is never skipped: it passes or fails on its exit code")
            failures = row["failures"] + (status == "retry")
            available = 0
            if status == "retry" and failures >= RETRY_LIMIT:
                status = "stuck"
                detail = f"no verdict after {failures} attempts; last: {detail}"
            elif status == "retry":
                available = time.time() + retry_delay(failures)
            db.execute("UPDATE jobs SET status=?,receipt=?,detail=?,pid=0,started=0,available=?,"
                       "notified=0,failures=?,dirty_since=0 WHERE id=?",
                       (status, receipt, detail, available, failures, ident))
            if status == "passed" and row["kind"] == KIND_COMMAND:
                # A passing command job is recorded only: nobody is told.
                db.execute("UPDATE jobs SET notified=1 WHERE id=?", (ident,))
            if status in ("passed", "skipped"):
                # The tip contains every merge it covers: their verdict is its verdict.
                db.execute("UPDATE jobs SET status=?,receipt=?,detail=?,notified=1 "
                           "WHERE covered_by=? AND status='covered'",
                           (status, receipt, f"covered by {ident}", ident))
            if status == "failed":
                # A SHA master cannot reach (merge discarded after enqueue) is
                # not measured again: no fix could land on it.
                orphaned = self.orphaned(row["repo"], row["sha"])
                if auto_remeasure and not orphaned and row["remeasures"] < AUTO_REMEASURE_LIMIT:
                    # Measure the same SHA again first. The first failure stays in
                    # history and nothing is notified: only a second failure is.
                    history = json.loads(row["history"]) + [{
                        "status": "failed", "receipt": receipt, "detail": detail, "at": time.time()}]
                    db.execute("UPDATE jobs SET status='queued',failures=0,available=0,pid=0,notified=1,"
                               "remeasures=remeasures+1,history=?,detail=? WHERE id=?",
                               (json.dumps(history), "auto remeasure after a failure: " + str(detail)[:300],
                                ident))
                # Otherwise the job stays failed with notified=0: the leader's
                # watch opens a fix issue for it. No pause, no automatic bisect.
            elif status == "passed" and row["remeasures"]:
                # The failure did not repeat on the same SHA.
                db.execute("UPDATE jobs SET detail=? WHERE id=?",
                           ("remeasure passed; intermittent \u2014 the first failure is in history", ident))

    def wait_checkout(self, ident, reason, detail, now=None):
        """Send a running command job back to wait for its checkout.

        ``reason`` is :data:`CHECKOUT_BUSY` or :data:`CHECKOUT_DIRTY`. Not an
        attempt: ``failures`` stays and the job never reaches ``stuck`` this
        way. A dirty wait keeps when it started (``dirty_since``), so the
        daemon can tell the owner once it has lasted DIRTY_NOTICE_AFTER."""
        if reason not in (CHECKOUT_BUSY, CHECKOUT_DIRTY):
            raise ValueError("invalid checkout wait")
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,dirty_since FROM jobs WHERE id=?", (ident,)).fetchone()
            if row is None or row["status"] != "running":
                return False
            dirty = (row["dirty_since"] or now) if reason == CHECKOUT_DIRTY else 0
            db.execute("UPDATE jobs SET status='retry',pid=0,started=0,available=?,detail=?,"
                       "attempts=MAX(attempts-1,0),dirty_since=?,"
                       "dirty_notified=CASE WHEN ?>0 THEN dirty_notified ELSE 0 END WHERE id=?",
                       (now + CHECKOUT_WAIT, f"{reason}: {detail}", dirty, dirty, ident))
        return True

    def dirty_overdue(self, now=None):
        """Command jobs waiting on a dirty checkout past DIRTY_NOTICE_AFTER
        whose owner has not been told."""
        now = time.time() if now is None else now
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM jobs WHERE kind='command' AND status='retry' AND dirty_since>0 "
                "AND dirty_notified=0 AND dirty_since<=?", (now - DIRTY_NOTICE_AFTER,))]

    def dirty_notified_mark(self, ident):
        with self.connect() as db:
            db.execute("UPDATE jobs SET dirty_notified=1 WHERE id=?", (ident,))

    def browser_begin(self, ident, now=None):
        """Mark ``ident``'s browser run started; False when another runs.

        One post-landing browser run per repository at a time: each drives
        Chromium processes, and the comparison is with the previous master
        run, so a tip that is skipped is covered by the next one. A skipped
        job records why.
        """
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
            if row is None:
                raise ValueError("unknown verification job")
            busy = db.execute(
                "SELECT id FROM jobs WHERE common=? AND id<>? AND browser='running' "
                "AND browser_started>?", (row["common"], ident, now - BROWSER_STALE)).fetchone()
            if busy is not None:
                db.execute("UPDATE jobs SET browser='skipped',browser_detail=?,browser_notified=1 "
                           "WHERE id=?",
                           (f"another post-landing browser run ({busy['id']}) was in progress; "
                            "the next landed tip is compared instead", ident))
                return False
            db.execute("UPDATE jobs SET browser='running',browser_started=?,browser_detail='',"
                       "browser_receipt=NULL,browser_notified=1 WHERE id=?", (now, ident))
            return True

    def browser_finish(self, ident, result, receipt=None, detail=""):
        if result not in BROWSER_RESULTS:
            raise ValueError("invalid browser result")
        with self.connect() as db:
            db.execute("UPDATE jobs SET browser=?,browser_receipt=?,browser_detail=?,"
                       "browser_notified=? WHERE id=?",
                       (result, receipt, str(detail)[:2000],
                        0 if result in BROWSER_NOTIFIED else 1, ident))

    def browser_unnotified(self):
        marks = ",".join("?" * len(BROWSER_NOTIFIED))
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                f"SELECT * FROM jobs WHERE browser IN ({marks}) AND browser_notified=0 "
                "ORDER BY created,rowid", BROWSER_NOTIFIED)]

    def browser_notified_mark(self, ident):
        with self.connect() as db:
            db.execute("UPDATE jobs SET browser_notified=1 WHERE id=?", (ident,))

    #: Statuses a waiting job can hold before a runner starts it: what
    #: :meth:`trim` may drop. A ``covered`` member is not waiting -- it rides
    #: on its tip -- and is handled through that tip.
    WAITING = ("pending", "queued", "retry")

    def trim(self, keep=QUEUE_MAX, max_age=QUEUE_MAX_AGE, now=None):
        """Cancel the waiting background jobs that will not be run.

        Two bounds, both per repository (claunch-flg0f.2): ``keep`` waiting
        background jobs are kept, the newest by enqueue time, and a job that
        has waited longer than ``max_age`` seconds is dropped whatever its
        place. ``0``/falsy turns a bound off.

        A merge whose tip this drops is not handed back to the pool the way
        :meth:`cancel` does: the point of the bound is that the merge will not
        be swept, and a member left ``queued`` would be the same work one row
        further down. The members a dropped tip covered are cancelled with it,
        and every reason names what happened, so ``delayed-sweep list`` and the
        row itself answer "why was this merge not swept".

        A repair row (``priority >= 0``) is an operator's ask and is never
        dropped. Returns ``{"cancelled": n, "expired": n, "capped": n,
        "covered": n}`` -- all zeros when nothing went.
        """
        keep, max_age = max(0, int(keep or 0)), max(0.0, float(max_age or 0))
        now = time.time() if now is None else float(now)
        out = {"cancelled": 0, "expired": 0, "capped": 0, "covered": 0}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            marks = ",".join("?" * len(self.WAITING))
            rows = [dict(r) for r in db.execute(
                "SELECT id,common,created FROM jobs WHERE status IN (" + marks + ") "
                "AND priority<0 ORDER BY created,rowid", self.WAITING)]
            reasons = {}
            by_common = {}
            for row in rows:
                by_common.setdefault(row["common"], []).append(row)
            for group in by_common.values():
                dropout = {}
                for row in group:
                    if max_age and now - float(row["created"] or 0) > max_age:
                        dropout[row["id"]] = (f"expired: waited "
                                              f"{(now - float(row['created'])) / 3600:.1f}h, "
                                              f"limit {max_age / 3600:.1f}h")
                kept = [r for r in group if r["id"] not in dropout]
                if keep and len(kept) > keep:
                    for row in kept[:len(kept) - keep]:
                        dropout[row["id"]] = (f"queue cap: kept the newest {keep} waiting "
                                              f"sweep(s) for this repository")
                reasons.update(dropout)
            for ident, reason in reasons.items():
                db.execute("UPDATE jobs SET status='cancelled',pid=0,available=0,detail=? "
                           "WHERE id=? AND status IN (" + marks + ")",
                           (f"cancelled: {reason}", ident, *self.WAITING))
                out["cancelled"] += 1
                out["expired" if reason.startswith("expired") else "capped"] += 1
                # The merges this tip covered share its fate (:meth:`cancel`
                # releases them; here they are dropped with the tip).
                out["covered"] += db.execute(
                    "UPDATE jobs SET status='cancelled',pid=0,available=0,detail=? "
                    "WHERE covered_by=? AND status='covered'",
                    (f"cancelled: its batch tip {ident} was dropped: {reason}", ident)).rowcount
        out["cancelled"] += out["covered"]
        return out

    def bounds(self, keep=QUEUE_MAX, max_age=QUEUE_MAX_AGE, limit=10, now=None):
        """What :meth:`trim` would bound, and what it already dropped.

        The read side of the bounds (claunch-flg0f.2): the policy in force, how
        many jobs wait per repository, and the most recent rows trim cancelled,
        with their reasons -- "why was this merge not swept" is answered from
        the queue, not from a log that has rotated."""
        keep, max_age = max(0, int(keep or 0)), max(0.0, float(max_age or 0))
        now = time.time() if now is None else float(now)
        marks = ",".join("?" * len(self.WAITING))
        with self.connect() as db:
            waiting = {}
            for row in db.execute(
                    "SELECT common, COUNT(*) AS n, MIN(created) AS oldest FROM jobs "
                    "WHERE status IN (" + marks + ") AND priority<0 GROUP BY common",
                    self.WAITING):
                waiting[row["common"]] = {"waiting": int(row["n"]),
                                          "oldest_hours": round((now - float(row["oldest"] or now))
                                                                / 3600, 1)}
            dropped = [dict(r) for r in db.execute(
                "SELECT id,common,sha,issue,owner,created,detail FROM jobs "
                "WHERE status='cancelled' AND (detail LIKE 'cancelled: queue cap:%' "
                "OR detail LIKE 'cancelled: expired:%') "
                "ORDER BY created DESC, rowid DESC LIMIT ?", (max(0, int(limit)),))]
        return {"queue_max": keep, "max_age": max_age,
                "waiting": waiting, "dropped": dropped}

    def cancel(self, job, reason, failed=False):
        """Operator escape hatch: drop a job that will never reach a verdict.

        A running runner is left to finish (it holds the test window and
        cleans up its checkout); its result no longer changes the row.

        ``failed`` withdraws a ``failed`` verdict instead (claunch-q4u3h): only
        a failed job is accepted, anything else is refused -- passed and
        skipped answer for their merge, and a covered job's verdict is its
        tip's. The receipt column and its file stay; the verdict moves to
        ``history`` with the receipt path, the runner's failure list and its
        length, so the failure can still be read from the queue. The merges a
        failed tip covered are left as they are: ``unbatch`` sweeps them alone."""
        if not reason or not reason.strip():
            raise ValueError("cancel requires a reason")
        if failed:
            return self._cancel_failed(job, reason.strip())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()
            if row is None:
                raise ValueError("unknown verification job")
            if row["status"] == "failed":
                raise ValueError("job already has a verdict: failed; "
                                 "add --failed to cancel a failed job (its receipt is kept)")
            if row["status"] in VERDICT_STATUSES:
                raise ValueError(f"job already has a verdict: {row['status']}")
            db.execute("UPDATE jobs SET status='cancelled',detail=?,available=0 WHERE id=?",
                       (f"cancelled: {reason.strip()}", job))
            # The merges it covered still need a verdict: back to the batching pool.
            db.execute("UPDATE jobs SET status='queued',covered_by=NULL,formed=0 "
                       "WHERE covered_by=? AND status='covered'", (job,))

    def _cancel_failed(self, job, reason):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if row is None:
                raise ValueError("unknown verification job")
            if row["status"] != "failed":
                raise ValueError(f"only a failed job is cancelled with --failed, not {row['status']}")
            try:
                failures = json.loads(row["detail"] or "")
            except (TypeError, ValueError):
                failures = None
            history = json.loads(row["history"] or "[]") + [{
                "status": "failed", "receipt": row["receipt"], "detail": row["detail"],
                "failed_tests": len(failures) if isinstance(failures, list) else None,
                "cancel_reason": reason, "at": time.time()}]
            db.execute("UPDATE jobs SET status='cancelled',detail=?,available=0,history=? WHERE id=?",
                       (f"cancelled (was failed): {reason}", json.dumps(history), job))

    def requeue(self, job):
        """Give a stuck or cancelled job a fresh set of attempts.

        The attempts start over; why the job stopped does not (claunch-q4u3h.1).
        ``detail`` names the status it left and the head of its old detail, and
        ``history`` keeps that detail whole with ``requeued: true``. The receipt
        column stays: the verdict ``cancel --failed`` withdrew still names its
        receipt there until the new run files one."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,detail,receipt,history FROM jobs WHERE id=?",
                             (job,)).fetchone()
            if row is None:
                raise ValueError("unknown verification job")
            if row["status"] not in ("stuck", "cancelled"):
                raise ValueError(f"only a stuck or cancelled job is requeued, not {row['status']}")
            before = row["detail"] or ""
            history = json.loads(row["history"] or "[]") + [{
                "status": row["status"], "receipt": row["receipt"], "detail": before,
                "requeued": True, "at": time.time()}]
            detail = f"requeued (was {row['status']})" + (f": {before[:300]}" if before else "")
            db.execute("UPDATE jobs SET status='queued',failures=0,available=0,notified=0,detail=?,"
                       "history=? WHERE id=?", (detail, json.dumps(history), job))

    def remeasure(self, repo, job, reason):
        """Leader action: measure a failed job's SHA again, at most REMEASURE_LIMIT times.

        Counted apart from the runner's automatic remeasure, whose count is in
        ``remeasures`` too; the history keeps every earlier verdict."""
        if not reason or not reason.strip():
            raise ValueError("remeasure requires a reason")
        common = self.common(repo)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if row is None or row["common"] != common:
                raise ValueError("unknown verification job for this repository")
            if row["status"] != "failed":
                raise ValueError(f"only a failed job is remeasured, not {row['status']}")
            if row["remeasures"] >= REMEASURE_LIMIT + AUTO_REMEASURE_LIMIT:
                raise ValueError("remeasure limit reached; open a fix issue for the failure")
            history = json.loads(row["history"]) + [{"status": row["status"], "receipt": row["receipt"],
                                                     "detail": row["detail"], "at": time.time()}]
            db.execute("UPDATE jobs SET status='queued',priority=0,failures=0,available=0,pid=0,notified=0,"
                       "remeasures=remeasures+1,history=?,detail=? WHERE id=?",
                       (json.dumps(history), f"remeasure {row['remeasures'] + 1}: {reason.strip()}", job))

    def release(self, repo, job, reason):
        raise ValueError(PAUSES_REMOVED)

    @classmethod
    def orphaned(cls, repo, sha):
        """True when refs/heads/master exists and does not contain sha."""
        ref = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", "refs/heads/master"],
                             capture_output=True)
        return ref.returncode == 0 and not cls.contains(repo, sha, "refs/heads/master")

    @staticmethod
    def contains(repo, ancestor, head):
        return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, head],
                              capture_output=True).returncode == 0

    def notified(self, ident):
        with self.connect() as db:
            db.execute("UPDATE jobs SET notified=1 WHERE id=?", (ident,))

    def suspects(self, job, limit=20):
        """Merges that can have broken ``job``'s sweep, and the merges stacked on top.

        ``suspects``: the first-parent merges after the newest passed sweep that is
        an ancestor of the job's SHA, up to and including that SHA -- the tree the
        sweep measured. Without such a sweep, the last ``limit`` merges before it.
        Those whose changed files meet a failing test (the file itself, or the module
        the test is named after) come first; the order inside each group is newest
        first. ``after``: merges that landed past the failed SHA. They were not
        measured, so they are not suspects, and a revert of a suspect may have to
        carry them."""
        row = self.get(job)
        repo, sha = row["repo"], row["sha"]
        passed = [j for j in self.status()["jobs"]
                  if j["common"] == row["common"] and j["status"] == "passed" and j["sha"] != sha
                  and self.contains(repo, j["sha"], sha)]
        base = max(passed, key=lambda j: j["created"])["sha"] if passed else None
        span = f"{base}..{sha}" if base else sha

        def merges(spec, *extra):
            try:
                return git(repo, "rev-list", "--first-parent", "--merges", *extra, spec).split()
            except subprocess.CalledProcessError:
                return []

        failing = set()
        try:
            for line in json.loads(row["detail"] or "[]"):
                head = str(line).split(" ", 1)[-1].split("::", 1)[0].split(" - ", 1)[0]
                if head.endswith(".py"):
                    failing.add(head)
        except (TypeError, ValueError):
            pass  # a detail that is not the runner's failure list names no tests
        stems = {Path(f).stem.removeprefix("test_") for f in failing}
        by_sha = {j["sha"]: j["issue"] for j in self.status()["jobs"] if j["common"] == row["common"]}

        def describe(merge):
            files = git(repo, "diff", "--name-only", merge + "^1", merge).split()
            meets = sorted(f for f in files if f in failing or Path(f).stem in stems)
            return {"sha": merge, "issue": by_sha.get(merge, ""),
                    "subject": git(repo, "log", "-1", "--format=%s", merge),
                    "meets_failing_tests": meets, "files": len(files)}

        found = [describe(m) for m in merges(span, *([] if base else ["-n", str(limit)]))]
        found.sort(key=lambda d: not d["meets_failing_tests"])  # stable: newest first inside a group
        after = []
        if self.contains(repo, sha, "refs/heads/master"):
            after = [{"sha": m, "issue": by_sha.get(m, ""), "subject": git(repo, "log", "-1", "--format=%s", m)}
                     for m in merges(f"{sha}..refs/heads/master")]
        return {"job": job, "sha": sha, "base": base, "failing_tests": sorted(failing),
                "suspects": found, "after": after}


def shard_count(sweep, row, checkout):
    """How many shards this job's sweep runs in (claunch-xavjh.3).

    Only the repository's own command is split: a job with its own
    ``command`` has no ``pytest tests`` target known to be shardable, and a
    snapshot whose sweep tool predates shards has no ``assemble``. Both run
    as one sweep, as before."""
    if row["command"] or not hasattr(sweep, "assemble"):
        return 1
    try:
        return len(sweep.shard_plan(checkout, getattr(sweep, "DEFAULT_SHARDS", 1)))
    except Exception:
        return 1


def _shard_receipt(sweep, checkout, sha, index, count):
    try:
        data = json.loads(sweep.shard_receipt_path(checkout, sha, index, count).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("commit") == sha else {}


def human_verdict(sweep, data):
    """``"skip"``/``"reject"`` when a person judged the run that filed
    ``data``; None otherwise, and always None for a snapshot whose
    ``tools/sweep.py`` predates the verdict (claunch-az237.8)."""
    reader = getattr(sweep, "human_verdict", None)
    return reader(data) if reader is not None and data else None


def finish_judged(queue, ident, verdict, receipt, record, data):
    """End the job on a person's verdict: ``skip`` -> ``skipped``, ``reject``
    -> ``failed`` without the automatic remeasure (a person already looked)."""
    by = record.get("by") or "a person"
    reason = f": {record['reason']}" if record.get("reason") else ""
    if verdict == "skip":
        queue.finish(ident, "skipped", receipt, f"HUMAN VERDICT skip by {by}{reason}")
    else:
        failures = list(data.get("failures") or []) or [f"HUMAN VERDICT reject by {by}{reason}"]
        queue.finish(ident, "failed", receipt, json.dumps(failures), auto_remeasure=False)


def run_shards(queue, ident, row, sweep, args, count):
    """Run the job's sweep shard by shard and give the queue one verdict.

    Each shard is a ``cmd_run`` of its own: it asks the test window for its
    own grant (a targeted run may take the window between two shards) and
    files its own shard receipt. A shard already green at this sha -- an
    earlier attempt, or the run before an automatic remeasure -- is not run
    again. The first red shard ends the job at once: the commit receipt is
    assembled from what ran (red, ``incomplete`` naming the rest) and the
    job is reported failed then, not after the remaining shards."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    sha = row["sha"]
    for index in range(count):
        done = _shard_receipt(sweep, args.repo, sha, index, count)
        if done.get("counts") and sweep.is_green(done):
            continue
        queue.progress(ident, f"shard {index + 1}/{count}")
        started = datetime.now(timezone.utc).isoformat()
        code = sweep.cmd_run(SimpleNamespace(**vars(args), shard=(index, count)))
        data = _shard_receipt(sweep, args.repo, sha, index, count)
        counts = data.get("counts") or {}
        fresh = data.get("started_at", "") >= started
        if fresh and human_verdict(sweep, data):
            # One shard's verdict is the job's (d3): the shards after it do
            # not run, and the commit receipt carries the verdict.
            dest, receipt = sweep.assemble(args.repo, sha, count)
            finish_judged(queue, ident, human_verdict(sweep, data), str(dest),
                          data[sweep.HUMAN_VERDICT], receipt)
            return
        if fresh and counts and code == 0 and sweep.is_green(data):
            continue
        if fresh and code == 1 and (counts.get("failed") or counts.get("error")):
            dest, receipt = sweep.assemble(args.repo, sha, count)
            queue.finish(ident, "failed", str(dest), json.dumps(receipt.get("failures") or []),
                         auto_remeasure=True)
            return
        queue.finish(ident, "retry", None,
                     f"shard {index + 1}/{count}: sweep execution exit {code}; no regression verdict")
        return
    dest, receipt = sweep.assemble(args.repo, sha, count)
    if sweep.is_green(receipt):
        queue.finish(ident, "passed", str(dest))
    else:
        queue.finish(ident, "retry", str(dest), "assembled receipt is not green; no regression verdict")


def browser_command(python, checkout, sha, priority):
    """The post-landing browser run of ``sha`` from the job's checkout."""
    return [str(python), str(Path(checkout) / BROWSER_TOOL), "--post-landing",
            "--repo", str(checkout), "--tip", sha, "--priority", str(priority)]


def supports_post_landing(tool):
    """Whether the checkout's browser tool knows ``--post-landing``.

    Read as text, without running it: the flag's spelling appears in the
    argparse declaration of every version that has it. An unreadable file
    counts as unsupported."""
    try:
        return "--post-landing" in Path(tool).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def run_browser(queue, ident, checkout, root, python, priority, runner=None):
    """Run the post-landing browser job on ``checkout`` and record its result.

    Never raises and never changes the sweep's status: a failure to run is
    recorded as ``cannot_tell`` with the reason (claunch-rq1x6). ``runner``
    replaces ``subprocess.run`` in tests.
    """
    run = runner or subprocess.run
    row = queue.get(ident)
    tool = Path(checkout) / BROWSER_TOOL
    if not tool.is_file():
        queue.browser_finish(ident, "skipped", detail=f"no {BROWSER_TOOL} at {row['sha'][:12]}")
        return
    if not supports_post_landing(tool):
        # A job queued before claunch-rq1x6 landed checks out a browser_job.py
        # that has no --post-landing; calling it ends in argparse's exit 2.
        # The checkout is judged only with its own code (claunch-kyyyf, d-oldsha).
        queue.browser_finish(ident, "skipped", detail=(
            f"{BROWSER_TOOL} at {row['sha'][:12]} has no --post-landing "
            "(predates claunch-rq1x6); browser verdict skipped"))
        return
    if not queue.browser_begin(ident):
        return
    env = dict(os.environ)
    # The job asks the window for its own background grant; a grant inherited
    # from the runner's environment would make it refuse (test_window.acquire).
    for key in ("CLAUNCH_WINDOW_GRANT_ID", "CLAUNCH_WINDOW_CLASS", "CLAUNCH_WINDOW_ADVISORY_N"):
        env.pop(key, None)
    env["CLAUNCH_SCRATCH"] = str(Path(root) / "browser")
    Path(env["CLAUNCH_SCRATCH"]).mkdir(parents=True, exist_ok=True)
    try:
        done = run(browser_command(python, checkout, row["sha"], priority), cwd=str(checkout),
                   env=env, capture_output=True, text=True, errors="replace",
                   timeout=BROWSER_PROCESS_LIMIT)
    except subprocess.TimeoutExpired:
        queue.browser_finish(ident, "cannot_tell",
                             detail=f"browser job ran past {BROWSER_PROCESS_LIMIT} s and was stopped")
        return
    except Exception as exc:
        queue.browser_finish(ident, "cannot_tell", detail=f"browser job did not start: {exc}")
        return
    out = (done.stdout or "") + (done.stderr or "")
    receipt = next((ln.split(":", 1)[1].strip() for ln in out.splitlines()
                    if ln.startswith("receipt:")), None)
    verdict = ""
    if receipt:
        try:
            verdict = json.loads(Path(receipt).read_text(encoding="utf-8")).get("verdict", "")
        except (OSError, ValueError):
            verdict = ""
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if verdict in ("ok", "baseline", "regressed", "persistent", "unstable", "cannot_tell"):
        detail = "\n".join(ln.strip() for ln in lines if ln.strip().startswith(
            ("regressed", "persistent", "unstable", "verdict:", "stopped at the budget")))
        queue.browser_finish(ident, verdict, receipt, detail)
    else:
        queue.browser_finish(ident, "cannot_tell", receipt,
                             f"exit {done.returncode}: " + " | ".join(lines[-5:]))


def board_for(repo):
    """The board a command job's failure is recorded on: ``repo``'s."""
    from .milestone import CliBoard
    return CliBoard(str(repo))


def _kill_tree(proc):
    """End ``proc`` and what it started (a shell's build, its compilers)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_command_in(command, cwd, log_path, timeout):
    """Run ``command`` through the shell in ``cwd``, output to ``log_path``.

    Answers ``(exit code, timed_out)``. On a timeout the command's whole
    process tree is ended and the exit is 124."""
    kw = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
          else {"start_new_session": True})
    with open(log_path, "ab") as out:
        out.write(f"$ {command}\n(cwd {cwd})\n".encode("utf-8"))
        out.flush()
        proc = subprocess.Popen(command, shell=True, cwd=str(cwd), stdout=out,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)
        try:
            return proc.wait(timeout=timeout), False
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            proc.wait()
            out.write(f"\ntimed out after {timeout}s\n".encode("utf-8"))
            return 124, True


def _log_tail(path, lines=COMMAND_TAIL):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


class CheckoutBusy(RuntimeError):
    """Another command job holds the long-lived checkout."""


@contextmanager
def checkout_lock(path):
    """Hold ``path``'s lock (one command job per checkout), or raise
    :class:`CheckoutBusy` at once: the job is retried later."""
    target = Path(path)
    lock = target.parent / (".claunch-deferred-" + hashlib.sha256(
        os.path.normcase(str(target)).encode()).hexdigest()[:16] + ".lock")
    handle = open(lock, "a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise CheckoutBusy(f"another command job runs in {target}") from exc
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


def _record_failure(row, detail_line):
    """``DEFERRED FAILED`` on the job's issue. A board that cannot be written
    changes no verdict: the failure is in the queue and the owner is told."""
    try:
        board_for(row["repo"]).comment(row["issue"], detail_line)
    except Exception as exc:  # noqa: BLE001 -- any board failure, logged
        log.warning("delayed sweep %s: %s not recorded on %s: %s",
                    row["id"], DEFERRED_FAILED, row["issue"], exc)


def _run_command_job(queue, ident, row, root):
    """A ``command`` job (claunch-8nhve): the command's exit code is the verdict.

    With a ``checkout`` the command runs there, detached at the job's commit:
    one job per checkout at a time, and a checkout with uncommitted changes
    is not touched. Either way the job waits (:meth:`Queue.wait_checkout`),
    which is no attempt and never makes it ``stuck``. Without one it runs in
    a temporary worktree of the job's ref, removed afterwards. Anything that
    keeps the command from starting is a retry; once it ran, it passed or
    failed."""
    from . import worktree as worktree_mod
    log_path = root / "command.log"
    timeout = int(row.get("timeout") or 0) or COMMAND_TIMEOUT
    temporary: Optional[Path] = None
    try:
        if row.get("checkout"):
            where = Path(row["checkout"])
            if not where.is_dir():
                raise ValueError(f"command checkout {where} does not exist")
            with ExitStack() as stack:
                try:
                    stack.enter_context(checkout_lock(where))
                except CheckoutBusy as exc:
                    queue.wait_checkout(ident, CHECKOUT_BUSY, str(exc))
                    return
                if git(where, "status", "--porcelain", "--untracked-files=no"):
                    queue.wait_checkout(ident, CHECKOUT_DIRTY,
                                        f"{where} has uncommitted changes; left as it is")
                    return
                if git(where, "rev-parse", row["ref"]) != row["sha"]:
                    raise ValueError("immutable checkpoint ref changed")
                git(where, "checkout", "--quiet", "--detach", row["sha"])
                code, timed_out = run_command_in(row["command"], where, log_path, timeout)
        else:
            repo_root = Path(worktree_mod.repo_root(row["repo"]) or row["repo"])
            temporary = Path(worktree_mod.temp_path(repo_root, "ds")[0])
            worktree_mod.create(repo_root, temporary.name, path=temporary, start=row["sha"],
                                detach=True, plain=True, purpose=worktree_mod.PURPOSE_TEMP)
            if git(temporary, "rev-parse", row["ref"]) != row["sha"]:
                raise ValueError("immutable checkpoint ref changed")
            where = temporary
            code, timed_out = run_command_in(row["command"], where, log_path, timeout)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        queue.finish(ident, "retry", str(log_path) if log_path.exists() else None, str(exc))
        return
    finally:
        if temporary is not None and os.path.lexists(temporary):
            from . import worktree_remove
            gone = worktree_remove.remove(row["repo"], temporary, explicit=True, force=True)
            if gone["state"] != worktree_remove.REMOVED:
                log.warning("delayed sweep %s: checkout %s %s (%s): %s", ident, temporary,
                            gone["state"], gone["code"], gone["reason"])
    if code == 0:
        queue.finish(ident, "passed", str(log_path))
        return
    why = f"timed out after {timeout}s" if timed_out else f"exit {code}"
    tail = _log_tail(log_path)
    queue.finish(ident, "failed", str(log_path), f"{why}\n{tail}" if tail else why)
    if queue.get(ident)["status"] == "failed":
        _record_failure(row, f"{DEFERRED_FAILED} @ {row['sha']} \u2014 job {ident}: "
                             f"`{row['command']}` {why}; log {log_path}"
                        + (f"\n{tail}" if tail else ""))


def run_one(queue, ident, scratch):
    """Run against a detached, clean checkout; infrastructural failures retry."""
    import shlex
    from types import SimpleNamespace
    row = queue.get(ident)
    if row["status"] != "running":
        raise ValueError("job has not been claimed")
    if row.get("kind") == KIND_COMMAND:
        root = Path(scratch) / ("delayed-sweep-" + ident) / str(row["attempts"])
        root.mkdir(parents=True, exist_ok=True)
        try:
            _run_command_job(queue, ident, row, root)
        except Exception as exc:  # noqa: BLE001 -- any runner failure is a retry
            queue.finish(ident, "retry", detail=str(exc))
        return
    # The script itself decides whether this repository is swept at all
    # (claunch-jkrxm): missing or unusable, the job ends ``skipped`` on this
    # first attempt -- the same file fails the same way on every attempt, so
    # it is neither retried nor parked for a requeue. The next merge's job
    # reads the script again.
    if not Path(row["tool"]).is_file():
        queue.skip_for_script(ident, script_skip_detail(row["tool"]), "running")
        return
    try:
        sweep = load_tool(row["tool"], row["command"])
    except ToolUnusable as exc:
        queue.skip_for_script(ident, script_skip_detail(row["tool"], str(exc)), "running")
        return
    root = Path(scratch) / ("delayed-sweep-" + ident) / str(row["attempts"])
    root.mkdir(parents=True, exist_ok=True)
    # The checkout is a temporary one under the worktrees root (kind ``ds``,
    # claunch-t9ska.12), where its removal is allowed; the attempt's root
    # (logs, browser scratch) stays in the scratch directory.
    from . import worktree as worktree_mod

    checkout: Optional[Path] = None
    try:
        repo_root = Path(worktree_mod.repo_root(row["repo"]) or row["repo"])
        checkout = Path(worktree_mod.temp_path(repo_root, "ds")[0])
        # through worktree.create (claunch-t9ska.3), git worktree add only:
        # the sweep has always run on a plain checkout of the commit
        worktree_mod.create(repo_root, checkout.name, path=checkout, start=row["sha"],
                            detach=True, plain=True, purpose=worktree_mod.PURPOSE_TEMP)
        if git(checkout, "rev-parse", row["ref"]) != row["sha"]:
            raise ValueError("immutable checkpoint ref changed")
        command = row["command"]
        python = Path(row["python"])
        if not command and (checkout / "pyproject.toml").is_file():
            # A Python project: install the snapshot's dependencies and
            # plugins in its own venv; pytest's repository pythonpath imports
            # the checked-out sources.
            env = dict(os.environ)
            env.pop("UV_PROJECT_ENVIRONMENT", None)
            env.pop("VIRTUAL_ENV", None)
            subprocess.run(["uv", "sync", "--extra", "test"], cwd=checkout,
                           env=env, check=True)
            python = checkout / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if not python.exists():
                raise ValueError("snapshot test environment has no Python interpreter")
            interpreter = (subprocess.list2cmdline([str(python), "-m", "pytest"])
                           if os.name == "nt" else shlex.join([str(python), "-m", "pytest"]))
            command = sweep.default_command(row["owner"] + "-" + ident).replace(
                "uv run --no-sync pytest", interpreter, 1)
        elif not command:
            # No pyproject.toml: the repository's script prepares whatever its
            # command needs, and its command is taken as it is (gds6-mb87).
            command = sweep.default_command(row["owner"] + "-" + ident)
        # A background job (priority < 0) asks the window as background work:
        # its grant is held to lane B (daemon/window.py, claunch-xavjh.2).
        priority = row["priority"]
        args = SimpleNamespace(repo=checkout, branch=row["ref"], command=command,
                               receipts=None, allow_dirty=False, priority=priority)
        count = shard_count(sweep, row, checkout)
        if count > 1:
            run_shards(queue, ident, row, sweep, args, count)
        else:
            from datetime import datetime, timezone
            started = datetime.now(timezone.utc).isoformat()
            code = sweep.cmd_run(args)
            receipt = sweep.receipt_path(checkout, row["sha"])
            data = json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else {}
            counts = data.get("counts") or {}
            fresh = data.get("started_at", "") >= started and data.get("commit") == row["sha"]
            if fresh and human_verdict(sweep, data):
                finish_judged(queue, ident, human_verdict(sweep, data), str(receipt),
                              data[sweep.HUMAN_VERDICT], data)
            elif fresh and counts and code == 0 and sweep.is_green(data):
                queue.finish(ident, "passed", str(receipt))
            elif fresh and code == 1 and (counts.get("failed") or counts.get("error")):
                queue.finish(ident, "failed", str(receipt), json.dumps(data.get("failures") or []),
                             auto_remeasure=True)
            else:
                queue.finish(ident, "retry", str(receipt) if receipt.exists() else None,
                             f"sweep execution exit {code}; no regression verdict")
        # The post-landing browser run, once the sweep has a final verdict --
        # one sweep or its shards: a job sent back for a retry or an automatic
        # remeasure runs it when it comes back, not twice.
        if queue.get(ident)["status"] in VERDICT_STATUSES:
            run_browser(queue, ident, checkout, root, python, priority)
    except Exception as exc:
        queue.finish(ident, "retry", detail=str(exc))
    finally:
        # Remove only this runner's checkout; logs and receipts stay available.
        if checkout is not None and os.path.lexists(checkout):
            # The one removal (claunch-t9ska.4), changes discarded: the sweep's
            # own temporary checkout does not stay (I12); a link inside goes
            # as itself, never followed.
            from . import worktree_remove

            gone = worktree_remove.remove(row["repo"], checkout, explicit=True, force=True)
            if gone["state"] != worktree_remove.REMOVED:
                # Warned only: the job's verdict and receipt are already
                # written and do not depend on it (claunch-t9ska.12 Q2).
                log.warning("delayed sweep %s: checkout %s %s (%s): %s", ident, checkout,
                            gone["state"], gone["code"], gone["reason"])
