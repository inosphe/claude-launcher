"""Bounded, two-phase cleanup of a managed session's test artifacts.

Plans are server-owned and short lived. Clients supply no paths or commands.
Missing completion evidence is a deferred item, never permission to guess.
The caller must hold the exclusive measurement window while applying a plan.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import basetemp_reaper as basetemp, open_files, paths
from .. import atomic

log = logging.getLogger(__name__)


class CleanupError(ValueError):
    pass


def _is_link(st) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _plain(path: Path) -> None:
    """Reject links/reparse points in the entire absolute ancestor chain."""
    for part in (path, *path.parents):
        if _is_link(part.lstat()):
            raise CleanupError(f"link or reparse point: {part}")


def _regular(path: Path) -> bool:
    """Whether ``path`` is a regular file itself, never through a link."""
    st = path.lstat()
    return stat.S_ISREG(st.st_mode) and not _is_link(st)


def _gitdir_verdict(gitfile: Path, data: bytes, tree: Path) -> str:
    """Where the gitdir named by a nested ``.git`` file lies: "inside" or "missing".

    A gitdir inside ``tree`` goes with it, and a gitdir that no longer exists
    belongs to nothing. Anything else -- an existing gitdir outside the tree,
    reached directly or through a link, or a file that names no gitdir -- may
    be a real linked worktree of another repository and is preserved.
    """
    text = data.decode("utf-8")
    target = text[len("gitdir: "):].strip() if text.startswith("gitdir: ") else ""
    if not target or "\n" in target or "\r" in target:
        raise CleanupError(f"nested linked worktree: {gitfile.parent} (no gitdir line)")
    # Git resolves a relative gitdir against the directory holding the file.
    real = os.path.normcase(os.path.realpath(os.path.join(gitfile.parent, target)))
    root = os.path.normcase(os.path.realpath(tree))
    if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
        return "inside"
    try:
        os.lstat(real)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError as exc:
        # A gitdir that cannot be looked at is not a gitdir that is gone.
        raise CleanupError(f"nested linked worktree: {gitfile.parent} (gitdir {real}: {exc.strerror})")
    raise CleanupError(f"nested linked worktree: {gitfile.parent} (gitdir {real})")


#: How long one plan may spend fingerprinting before the rest of its items are
#: reported unmeasured. The MCP client gives up after 120s and the daemon's
#: work does not stop with it, so a plan must answer well inside that.
PLAN_BUDGET = 60.0

#: A refused apply is not the caller's to retry: the caller's turn ends and
#: nobody asks again -- which is exactly the state auto-release runs in
#: (claunch-q4cqy.2). The daemon keeps the request in the session's cleanup
#: folder and replans it when the measurement window frees up. The bounds keep
#: a schedule from becoming a silent claim on disk that never runs and never
#: gives up.
SCHEDULE_TTL = 24 * 3600.0
SCHEDULE_MAX_ATTEMPTS = 20
SCHEDULE_NAME = "scheduled.json"

#: How often the suppressed unreadable-``expires_at`` lines are summarized
#: while the record is still there. The per-record first line is the pointer;
#: this periodic line is what says the record is still not fixed
#: (claunch-tnmbk.2).
UNREADABLE_SUMMARY_SECONDS = 30 * 60.0

#: ``_context()`` refusals that mean the session itself is gone. A scheduled run
#: that hits one of these gives up instead of retrying, because no later attempt
#: can bring the session back. Matched exactly: a refusal that merely mentions a
#: session ("invalid session name in ...") says nothing about the session being
#: over, and abandoning on it would drop a cleanup that could still run
#: (claunch-q4cqy.2 review, finding 5).
SESSION_GONE = frozenset({
    "a managed session is required",
    "unknown session",
    "cleanup is only available to a live session",
})


def _expires_at(record: dict):
    """The record's expiry as a number, or None when it cannot be read.

    ``expires_at`` is whatever is on disk: a hand-edited file, or one an older
    version wrote, can carry anything there. ``float()`` used to raise on it
    inside the 60-second pass, and ``scheduled_clock`` catches Exception around
    the whole pass -- so one unreadable record stopped every session's cleanup
    for that minute, again on the next one, with no self-healing
    (claunch-tnmbk).
    """
    try:
        return float(record.get("expires_at") or 0)
    except (TypeError, ValueError):
        return None


def _expired(record: dict, now: float) -> bool:
    """Whether the record is past its TTL. An unreadable one is not expired.

    Deleting a schedule on a value nobody can read would be a guess about a
    request that may still be live, so the sweep leaves the record where it is
    and costs one line when it is first seen for as long as it stays (repeats
    are counted and reported in the periodic summary -- `_note_unreadable`).
    """
    expires_at = _expires_at(record)
    return expires_at is not None and expires_at <= now


def _attempts(record: dict) -> int:
    """How many times this schedule has been tried, or 0 when unreadable.

    ``attempts`` comes off disk like ``expires_at``: a hand-edited file or one
    an older version wrote can carry anything there. ``int()`` used to raise on
    it in four places -- twice in ``schedule()`` (so the caller's request failed
    and no record was written) and twice in ``run_scheduled()`` (so the bound
    never advanced and the same record came back on every pass, with no
    self-healing; claunch-tnmbk.1).

    An unreadable count reads as "not tried yet". The other reading -- the bound
    itself -- would drop a request that may still be live on a value nobody can
    read, which is the guess the expiry rules refuse to make. Retries stay
    bounded either way: each run writes a readable count back, so the record
    still gives up at SCHEDULE_MAX_ATTEMPTS.
    """
    try:
        return int(record.get("attempts") or 0)
    except (TypeError, ValueError):
        return 0


#: Threads that read one tree's subdirectories at once. A cold directory read
#: waits on the disk, not the CPU (claunch-lrt95.15: 17,719 directories took
#: 12.4 s cold and 0.22 s cached), so several reads in flight finish sooner.
WALK_WORKERS = 8
#: Seconds the subtrees are read one after another before the rest are read in
#: parallel. A tree already in the page cache is done inside this time, and
#: threads only slow it down (48,654 files: 1.29 s in one thread, 8.7 s in
#: eight); a cold one is not, and that is where parallel reads pay off.
SERIAL_FIRST = 1.0


#: Directory listings kept between plans, by path: ``(dev, inode, mtime_ns,
#: read_at_ns, sorted entry names, names of the entries that are directories)``.
#: A directory's mtime changes when an entry is added, removed or renamed in it,
#: so an unchanged directory is not listed again; every entry is still
#: ``lstat``-ed on each plan, so a size or mtime change of a file shows at
#: once (claunch-lrt95.15.1). The cache is for plan only: apply reads the disk.
_LISTINGS: dict = {}
#: Entries (names) kept at most; past it the cache is emptied.
LISTING_CACHE_ENTRIES = 400_000
#: A listing read within this many ns of the directory's mtime is not reused:
#: the clock tick of the mtime may still have held a later change.
LISTING_SETTLE_NS = 2_000_000_000
_listing_entries = 0


def _list_dir(path: str, st, reuse: bool):
    """Sorted names in ``path`` and the sorted subset that are directories."""
    global _listing_entries
    if reuse:
        hit = _LISTINGS.get(path)
        if hit and hit[:3] == (st.st_dev, st.st_ino, st.st_mtime_ns):
            return hit[4], hit[5]
    read_at = time.time_ns()
    dirs, names = [], []
    with os.scandir(path) as entries:
        for entry in entries:
            names.append(entry.name)
            if entry.is_dir():
                dirs.append(entry.name)
    names.sort()
    dirs.sort()
    if not reuse:
        return names, dirs
    if read_at - st.st_mtime_ns > LISTING_SETTLE_NS:
        if _listing_entries > LISTING_CACHE_ENTRIES:
            _LISTINGS.clear()
            _listing_entries = 0
        _listing_entries += len(names)
        _LISTINGS[path] = (st.st_dev, st.st_ino, st.st_mtime_ns, read_at, names, dirs)
    else:
        _LISTINGS.pop(path, None)
    return names, dirs


def _walk_part(base: str, start: str, shallow: bool, path: Path, worktree: bool,
               deadline: float | None, reuse: bool = False,
               cancel: threading.Event | None = None):
    """Digest the entries below ``start``; names stay relative to ``base``.

    ``shallow`` reads only ``start``'s own entries and also returns the
    subdirectories to read next. The parts are joined in a fixed order by
    :func:`_snapshot`, so the fingerprint does not depend on thread timing.
    The walk is depth first with sorted names, as ``os.walk`` was, so the
    digest of a tree is the same whether or not a listing came from the cache.
    """
    digest = hashlib.sha256()
    size = files = dirs_seen = 0
    children = []
    stack = [(start, os.lstat(start))]
    while stack:
        root, root_st = stack.pop()
        if deadline is not None and time.monotonic() > deadline:
            raise CleanupError("not measured within the plan's time budget; request a new plan")
        if cancel is not None and cancel.is_set():
            raise CleanupError("not measured: another subtree of this tree failed")
        # Relative names by slicing: Path.relative_to per entry was most of
        # the plan's CPU time on large basetemps (claunch-30rkn).
        prefix = "" if root == base else root[len(base) + 1:] + os.sep
        names, listed_dirs = _list_dir(root, root_st, reuse)
        listed = set(listed_dirs)
        descend = []
        for name in names:
            item = os.path.join(root, name)
            relative = prefix + name
            st = os.lstat(item)
            if _is_link(st):
                # A link inside the tree is unlinked, never followed: only the
                # link and its target string are evidence, so a retargeted link
                # changes the fingerprint. A Windows junction is not entered.
                digest.update(repr((relative, "link", st.st_ino,
                                    st.st_mtime_ns, os.readlink(item))).encode())
                continue
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise CleanupError(f"special file: {item}")
            if name == ".git" and stat.S_ISREG(st.st_mode) and root != base:
                if worktree:
                    raise CleanupError(f"nested linked worktree: {root}")
                # The verdict and the file's bytes are evidence: a gitdir
                # rewritten after the plan changes the fingerprint even when
                # size and mtime are restored, and apply re-judges it.
                gitfile = Path(item)
                data = gitfile.read_bytes()
                digest.update(repr((relative, "gitdir",
                                    _gitdir_verdict(gitfile, data, path), data)).encode())
            digest.update(repr((relative, st.st_mode, st.st_ino,
                                st.st_size, st.st_mtime_ns)).encode())
            if stat.S_ISREG(st.st_mode):
                files += 1
                size += st.st_size
            else:
                dirs_seen += 1
                if name in listed:
                    descend.append((item, st))
        if shallow:
            children = [item for item, _ in descend]
            break
        stack.extend(reversed(descend))
    return digest.hexdigest(), size, files, dirs_seen, children


def _snapshot(path: Path, deadline: float | None = None, reuse: bool = False) -> dict:
    """Fingerprint and size of the tree at ``path``.

    ``reuse`` lets a directory whose mtime is unchanged since its last listing
    skip the listing; the fingerprint is the same as a full read (a test holds
    that). Apply passes ``False``: what it deletes is judged on the disk.
    """
    _plain(path)
    # A preview worktree (a top-level .git file) keeps the strict rule: its
    # removal goes through git, and nested worktrees inside it are not ours.
    top = path / ".git"
    worktree = os.path.lexists(top) and _regular(top)
    base = os.fspath(path)
    started = time.monotonic()
    first, size, files, dirs_seen, children = _walk_part(
        base, base, True, path, worktree, deadline, reuse)
    parts = [first]
    index = 0
    while index < len(children) and time.monotonic() - started < SERIAL_FIRST:
        part, part_size, part_files, part_dirs, _ = _walk_part(
            base, children[index], False, path, worktree, deadline, reuse)
        parts.append(part)
        size += part_size
        files += part_files
        dirs_seen += part_dirs
        index += 1
    rest = children[index:]
    if rest:
        cancel = threading.Event()
        pool = ThreadPoolExecutor(max_workers=min(WALK_WORKERS, len(rest)))
        try:
            futures = [pool.submit(_walk_part, base, child, False, path, worktree,
                                   deadline, reuse, cancel)
                       for child in rest]
            # Joined in directory order, so a failure reports the first
            # subtree in that order and the digest never depends on timing.
            for future in futures:
                part, part_size, part_files, part_dirs, _ = future.result()
                parts.append(part)
                size += part_size
                files += part_files
                dirs_seen += part_dirs
        except BaseException:
            # Reads not started are dropped and a running one stops at its
            # next directory, so the failure is reported without waiting for
            # the rest of the tree (claunch-lrt95.15.1).
            cancel.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)
    digest = hashlib.sha256()
    digest.update("".join(parts).encode())
    st = path.stat()
    digest.update(repr((st.st_dev, st.st_ino, st.st_mtime_ns)).encode())
    return {"fingerprint": digest.hexdigest(), "bytes": size, "files": files,
            "dirs": dirs_seen, "seconds": time.monotonic() - started}


def _walk_error(error):
    raise error


def _unlink_links(path: Path) -> None:
    """Remove every link under ``path`` -- the link itself, never its target.

    Explicit, so deletion does not rest on rmtree declining to follow a link.
    A Windows directory link or junction is removed with rmdir, which takes
    the reparse point and leaves the target's contents.
    """
    for root, dirs, names in os.walk(path, followlinks=False, onerror=_walk_error):
        for name in [*dirs, *names]:
            item = os.path.join(root, name)
            st = os.lstat(item)
            if not _is_link(st):
                continue
            if name in dirs:
                dirs.remove(name)
            if getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY:
                os.rmdir(item)
            else:
                os.unlink(item)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=30)
    if result.returncode:
        raise CleanupError(result.stderr.strip() or f"git exited {result.returncode}")
    return result.stdout


def _foreign_names() -> set:
    """Conservatively reserve all other instances' names; unreadable = stop."""
    own = paths.daemon_dir().resolve()
    base = paths.base_home()
    instances = [base / "daemon"]
    if (base / "daemons").exists():
        instances.extend((base / "daemons").iterdir())
    names = set()
    for directory in instances:
        if not directory.is_dir() or directory.resolve() == own:
            continue
        db = directory / "sessions.db"
        if db.exists():
            with sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True) as conn:
                records = [json.loads(row[0]) for row in conn.execute("SELECT data FROM sessions")]
        elif (directory / "sessions.json").exists():
            records = json.loads((directory / "sessions.json").read_text(encoding="utf-8"))
        else:
            continue
        if not isinstance(records, list):
            raise CleanupError(f"unreadable registry: {directory}")
        for record in records:
            name = record["def"]["name"]
            if not isinstance(name, str) or not name:
                raise CleanupError(f"invalid session name in {directory}")
            names.add(name)
    return names


def _registered_worktrees(repo: Path) -> set:
    """Resolved paths of ``repo``'s linked worktrees; empty if git cannot say.

    Only widens what a plan looks at: every listed path is still judged by
    ``Cleanup._item`` before anything is removed.
    """
    try:
        listing = _git(repo, "worktree", "list", "--porcelain", "-z")
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    return {Path(x[9:]).resolve() for x in listing.split("\0") if x.startswith("worktree ")}


def _scratch_artifact(path: Path, registered: set) -> bool:
    """Whether a scratch entry is a test artifact whatever its name.

    The name rule alone missed nearly every preview worktree sessions made
    (`preview-r2`, `bt-preview`; claunch-30rkn): a registered worktree, a
    completed-run receipt, or a pytest ``-n`` basetemp (``popen-gw*``) is
    listed so the plan shows it, as ready or with the reason it stays.
    """
    try:
        if _is_link(path.lstat()) or not path.is_dir():
            return False
        if path.resolve() in registered or os.path.lexists(path / basetemp.RUN_SUMMARY):
            return True
        return any(entry.name.startswith("popen-gw") for entry in os.scandir(path))
    except OSError:
        return False


def scratch_candidate(path: Path, session: str, registered: set) -> bool:
    """Whether a scratch entry is one cleanup would consider.

    The single copy of the rule: the Artifacts page lists what a plan would
    take, so it asks this function rather than restating the names
    (claunch-bgs76.1). Two copies had already been written once, and a rule
    that only one of them follows makes the page and the plan disagree about
    the same directory.
    """
    if (path.name.startswith("pytest-") or path.name == "browser"
            or (path.name.startswith(session + "-") and "preview" in path.name)):
        return True
    return _scratch_artifact(path, registered)


class Cleanup:
    def __init__(self, manager):
        self.manager = manager
        self.plans = {}
        # Plans of different sessions may now run at once (claunch-30rkn).
        self._plans_lock = threading.Lock()
        # Session name -> {"suppressed": int} for records whose ``expires_at``
        # cannot be read. Daemon memory only: ``scheduled.json`` is the user's
        # file and keeps its format (claunch-tnmbk.2).
        self._unreadable = {}
        self._unreadable_suppressed = 0
        self._unreadable_reported_at = None
        self._unreadable_lock = threading.Lock()

    def _context(self, session):
        if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session):
            raise CleanupError("a managed session is required")
        current = next((s for s in self.manager.list() if s.sdef.name == session), None)
        if current is None:
            raise CleanupError("unknown session")
        if current.exited or getattr(current, "held_at", None):
            raise CleanupError("cleanup is only available to a live session")
        return Path(current.sdef.cwd), paths.session_scratch_dir(session), basetemp.default_root()

    def _candidates(self, session, scratch, root, repo):
        sessions = self.manager.list()
        names = {s.sdef.name for s in sessions}
        foreign = _foreign_names()
        registered = _registered_worktrees(repo) if scratch.exists() else set()
        result = []
        for directory, area in ((root, "basetemp"), (scratch, "scratch")):
            if not directory.exists():
                continue
            _plain(directory)
            for path in sorted(directory.iterdir()):
                if area == "basetemp":
                    if basetemp.owner(path.name, names) != session:
                        continue
                    reserved = any(basetemp.matches(path.name, name) for name in foreign)
                else:
                    if not scratch_candidate(path, session, registered):
                        continue
                    reserved = False
                reason = "other daemon owns matching name" if reserved else ""
                for live in sessions:
                    if live.exited and not getattr(live, "held_at", None):
                        continue
                    cwd = Path(live.sdef.cwd).resolve()
                    target = path.resolve()
                    if cwd == target or target in cwd.parents:
                        reason = "a live or held session uses this directory"
                result.append((path, reason))
        return result

    def _item(self, path, repo, reserved="", deadline=None, stats=None, reuse=False):
        row = {"path": str(path), "status": "cleanup_pending"}
        try:
            if reserved:
                raise CleanupError(reserved)
            snapshot = _snapshot(path, deadline, reuse)
            # Walk statistics go to the plan's log line, not into the row.
            dirs, seconds = snapshot.pop("dirs"), snapshot.pop("seconds")
            if stats is not None:
                stats["dirs"] += dirs
                stats["files"] += snapshot["files"]
                stats["bytes"] += snapshot["bytes"]
                stats["walk"] += seconds
            row.update(snapshot)
            if not path.is_dir():
                raise CleanupError("not a directory")
            git = path / ".git"
            if git.exists() and _regular(git):
                # Only detached, clean, registered preview worktrees. Never force,
                # prune other registrations, or remove an integration proof ref.
                listing = _git(repo, "worktree", "list", "--porcelain", "-z")
                registered = {Path(x[9:]).resolve() for x in listing.split("\0")
                              if x.startswith("worktree ")}
                if path.resolve() not in registered:
                    raise CleanupError("worktree is not registered in this repository")
                if _git(path, "status", "--porcelain", "--untracked-files=all", "--ignored"):
                    raise CleanupError("worktree has changed, untracked or ignored files")
                result = subprocess.run(["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"],
                                        capture_output=True, timeout=30)
                if result.returncode != 1:
                    raise CleanupError("preview must have a detached HEAD")
                head = _git(path, "rev-parse", "HEAD").strip()
                preserving_refs = _git(repo, "for-each-ref", "--format=%(refname)",
                                       "--contains", head, "refs/").splitlines()
                if not preserving_refs:
                    raise CleanupError("detached HEAD has no preserving persistent ref")
                row.update(kind="worktree", head=head, preserving_refs=preserving_refs,
                           retained_refs="all preview refs are preserved")
            else:
                receipt = path / basetemp.RUN_SUMMARY
                if not _regular(receipt):
                    # A linked receipt could vouch for a run this tree never had.
                    raise CleanupError("test run receipt is not a regular file")
                summary = json.loads(receipt.read_text(encoding="utf-8"))
                if not isinstance(summary, dict) or not summary.get("finished_at") or type(summary.get("exit_code")) is not int:
                    raise CleanupError("no completed test run receipt")
                start = datetime.fromisoformat(str(summary.get("started_at", "")).replace("Z", "+00:00"))
                end = datetime.fromisoformat(str(summary["finished_at"]).replace("Z", "+00:00"))
                if start.tzinfo is None or end.tzinfo is None or end < start:
                    raise CleanupError("invalid test run times")
                row.update(kind="test", run=summary, seconds=(end - start).total_seconds())
            row["status"] = "ready"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # "Too many open files" on its own leaves the reader guessing
            # whether this daemon was capped or the machine ran out; the
            # process's own limit answers that (claunch-wo1zj.1).
            row["reason"] = str(exc) + open_files.exhaustion_note(exc)
        return row

    def plan(self, session, budget=PLAN_BUDGET):
        repo, scratch, root = self._context(session)
        started = time.monotonic()
        deadline = started + budget
        token = secrets.token_hex(16)
        stats = {"dirs": 0, "files": 0, "bytes": 0, "walk": 0.0}
        items = [self._item(p, repo, why, deadline, stats, reuse=True)
                 for p, why in self._candidates(session, scratch, root, repo)]
        # One INFO line per plan, so a slow /api/artifact-cleanup request can be
        # attributed to a session and to what its walk had to read
        # (claunch-lrt95.15).
        log.info("cleanup: plan for %s: %d item(s), %d dir(s), %d file(s), %d byte(s), "
                 "walk %.2fs of %.2fs",
                 session, len(items), stats["dirs"], stats["files"], stats["bytes"],
                 stats["walk"], time.monotonic() - started)
        now = time.time()
        plan = {"plan_id": token, "session": session, "created_at": now, "items": items}
        standing = self._schedule_record(session)
        if standing:
            # A scheduler is already waiting for the window; a caller that sees
            # this reports it instead of scheduling its own retry
            # (claunch-q4cqy.2 review, finding 3).
            plan["scheduled"] = {key: standing.get(key) for key in
                                 ("created_at", "expires_at", "attempts", "last_reason")}
        with self._plans_lock:
            self.plans = {k: v for k, v in self.plans.items() if now - v["created_at"] < 600}
            # One outstanding plan per session, bounded by the session registry.
            self.plans = {k: v for k, v in self.plans.items() if v["session"] != session}
            self.plans[token] = plan
        return plan

    # ---- scheduled applies -------------------------------------------------- #

    def _schedule_file(self, session) -> Path:
        return paths.session_dir(session) / "cleanup" / SCHEDULE_NAME

    def _schedule_record(self, session):
        """The schedule waiting for this session, or None.

        A record that cannot be read is treated as absent: the caller still has
        the plan, and a corrupt file must not stop a later apply from being
        scheduled again.
        """
        target = self._schedule_file(session)
        try:
            if not _regular(target):
                return None
            record = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get("session") != session:
            return None
        return record

    def scheduled_record(self, session):
        """The cleanup already waiting for this session, or None.

        Callers use this to say "already scheduled" instead of scheduling a
        second time; the record itself is what the clock runs.
        """
        return self._schedule_record(session)

    def _write_schedule(self, record) -> None:
        folder = self._schedule_file(record["session"]).parent
        folder.mkdir(exist_ok=True)
        _plain(folder)
        target = folder / SCHEDULE_NAME
        temporary = folder / (SCHEDULE_NAME + ".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        atomic.replace(temporary, target)

    def schedule(self, session, reason):
        """Remember that this session's cleanup must run when the window frees.

        Scheduling again keeps the first clock and the attempt count; only the
        reason is refreshed. A caller that retries its own apply therefore does
        not reset the bound that eventually gives up.

        A record that has already given up -- expired or out of attempts -- is
        not inherited: handing its clock to a new request would make the answer
        "scheduled" for a request the daemon will never run (claunch-q4cqy.2
        review, finding 1). A record whose expiry cannot be read counts as
        given up for the same reason: inheriting the value would carry it
        forward, and neither the sweep nor the clock would ever settle it
        (claunch-tnmbk).
        """
        self._context(session)  # a schedule belongs to a live session
        now = time.time()
        previous = self._schedule_record(session)
        spent = (not previous
                 or _expires_at(previous) is None
                 or _expired(previous, now)
                 or _attempts(previous) >= SCHEDULE_MAX_ATTEMPTS)
        record = {
            "session": session,
            "created_at": now if spent else previous["created_at"],
            "expires_at": now + SCHEDULE_TTL if spent else previous["expires_at"],
            "attempts": 0 if spent else _attempts(previous),
            "last_reason": str(reason or ""),
        }
        self._write_schedule(record)
        return record

    def unschedule(self, session, why="") -> None:
        """Drop the schedule; ``why`` stays in the log, not on disk."""
        target = self._schedule_file(session)
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
        if why:
            log.info("cleanup: schedule for %s dropped (%s)", session, why)

    def scheduled(self):
        """Live sessions whose cleanup is waiting for the window.

        A record past its TTL is dropped here: nothing else walks this folder,
        and ``schedule()`` treats an expired record as absent, so leaving the
        file would only keep a dead request on disk (claunch-q4cqy.2 review,
        finding 2).

        The dropped set is not the manager's list: a session that ended, was
        held, or was removed from the manager is not in it, so its expired
        record would never be reached and would stay forever
        (claunch-trh9f.18.1). Expired records are therefore swept from the
        session directories first, whoever owns them.
        """
        now = time.time()
        self._drop_expired(now)
        names = []
        for current in self.manager.list():
            if current.exited or getattr(current, "held_at", None):
                continue  # the exit funnel's reaper owns an ended session
            name = current.sdef.name
            record = self._schedule_record(name)
            if not record:
                continue  # dropped as expired by the sweep, if it was
            names.append(name)
        return names

    def _drop_expired(self, now) -> None:
        """Delete every expired schedule record, live session or not.

        The record is read through the session name the directory gave, not
        through the walked path: ``_schedule_record`` checks that it is a
        regular file and that its own ``session`` key is that name, so a file
        another session owns -- or anything else that landed in the folder --
        is left alone. Expiry is the only condition; a record that has not
        expired is a request the exit funnel may still run.

        An unreadable ``expires_at`` keeps its record: the value nobody can
        read is not evidence the request is over. Plan A of claunch-tnmbk.2
        is in ``_note_unreadable`` -- one line per record, its repeats
        counted and summarized, resolved lines right away.
        """
        try:
            names = sorted(item.name for item in paths.sessions_root().iterdir())
        except OSError:
            return
        unreadable = set()
        for name in names:
            record = self._schedule_record(name)
            if not record:
                continue  # a record that disappeared is resolved after the walk
            if _expired(record, now):
                self.unschedule(name, "expired")
                self._note_resolved(name, record)
            elif _expires_at(record) is None:
                unreadable.add(name)
                self._note_unreadable(name, record, now)
            else:
                self._note_resolved(name, record)
        for name in sorted(self._unreadable_names() - unreadable):
            self._note_resolved(name, None)

    def _unreadable_names(self) -> set:
        with self._unreadable_lock:
            return set(self._unreadable)

    def _note_unreadable(self, session, record, now) -> None:
        """Log an unreadable ``expires_at`` once per record; summarize the rest.

        Plan A of claunch-tnmbk.2. The record is the thing under
        investigation, so the first sighting keeps its line -- the existing
        ``schedule for %s`` wording, which is the only pointer once repeats
        stop. Later passes over the same record only count themselves, and
        every ``UNREADABLE_SUMMARY_SECONDS`` one line reports how many records
        are still unreadable and how many lines they suppressed in the window,
        so the last word on the record still says it is not fixed.

        Two counts answer two questions, and neither borrows from the other:
        ``suppressed`` is the record's own total since it was first seen (the
        resolution line reports it -- "how much noise was this record"), while
        the summary reports a window counter that takes every repeat in the
        open window once, whether or not that record is later resolved. A
        resolution therefore leaves the window's number alone: taking a
        record's total out of a counter the last summary had already flattened
        made the next summary under-report the records still unreadable, and
        taking out only its share made the number depend on when the record
        happened to resolve (claunch-o58gn).

        The mark lives in daemon memory, not in the record: ``scheduled.json``
        is the user's file, and another reader may parse it, so its format is
        not ours to extend. The price is one more first line per record after
        a daemon restart, which is accepted.
        """
        with self._unreadable_lock:
            entry = self._unreadable.get(session)
            first = entry is None
            if first:
                self._unreadable[session] = {"suppressed": 0}
                if self._unreadable_reported_at is None:
                    self._unreadable_reported_at = now
            else:
                entry["suppressed"] += 1
                self._unreadable_suppressed += 1
            due = (not first
                   and now - self._unreadable_reported_at >= UNREADABLE_SUMMARY_SECONDS)
            summary = (len(self._unreadable), self._unreadable_suppressed) if due else None
            if due:
                self._unreadable_suppressed = 0
                self._unreadable_reported_at = now
        if first:
            log.info("cleanup: schedule for %s has an unreadable expires_at"
                     " (%r) -- left alone", session, record.get("expires_at"))
        elif summary is not None:
            log.info("cleanup: %d scheduled record(s) still have an unreadable"
                     " expires_at; %d repeated line(s) suppressed in the last"
                     " %d minutes", summary[0], summary[1],
                     int(UNREADABLE_SUMMARY_SECONDS // 60))

    def _note_resolved(self, session, record) -> None:
        """One line the moment an unreadable record changes state.

        The two outcomes lead to different follow-ups -- a readable value
        means somebody fixed the file, a missing record means something else
        removed it -- so they are two messages. Each carries the number of
        repeated lines it suppressed since it was first seen, so the reader
        knows how much of the noise this record stood for.

        The open window's count is not touched: it counts the lines the window
        suppressed, and this record's repeats were among them. Removing them
        here made the next summary depend on when the record happened to be
        resolved and under-reported the records still unreadable
        (claunch-o58gn).
        """
        with self._unreadable_lock:
            entry = self._unreadable.pop(session, None)
            if entry is None:
                return
            if not self._unreadable:
                self._unreadable_suppressed = 0
                self._unreadable_reported_at = None
        if record is None:
            log.info("cleanup: schedule for %s is gone; %d repeated line(s) were"
                     " suppressed while its expires_at was unreadable",
                     session, entry["suppressed"])
        else:
            log.info("cleanup: schedule for %s now has a readable expires_at"
                     " (%r); %d repeated line(s) were suppressed while it was"
                     " unreadable", session, record.get("expires_at"),
                     entry["suppressed"])

    def run_scheduled(self, session):
        """Plan and apply again, now that the caller holds the window.

        Whatever remains after this run is what a re-plan would produce again --
        a missing receipt, a changed tree -- so the schedule is dropped either
        way. Repeating it would only spend the window.
        """
        record = self._schedule_record(session)
        if not record:
            return {"status": "none", "session": session}
        if _expires_at(record) is None:
            # Not expired, so the request still stands: running it is what
            # heals the record, since a run drops the schedule either way.
            log.info("cleanup: schedule for %s has an unreadable expires_at"
                     " (%r) -- running it now", session, record.get("expires_at"))
        if (_expired(record, time.time())
                or _attempts(record) >= SCHEDULE_MAX_ATTEMPTS):
            self.unschedule(session, "expired")
            return {"status": "expired", "session": session,
                    "attempts": _attempts(record)}
        record["attempts"] = _attempts(record) + 1
        try:
            self._write_schedule(record)
            plan = self.plan(session)
            document = self.apply(session, plan["plan_id"])
        except CleanupError as exc:
            if str(exc) in SESSION_GONE:
                # Ended, unknown or not live: the exit funnel's reaper owns it
                # now, and retrying cannot bring the session back.
                self.unschedule(session, str(exc))
                return {"status": "abandoned", "session": session,
                        "reason": str(exc)}
            record["last_reason"] = str(exc)
            self._write_schedule(record)
            return {"status": "cleanup_pending", "session": session,
                    "reason": str(exc)}
        self.unschedule(session, "ran")
        return {"status": "ran", "session": session,
                "removed": document.get("removed", 0),
                "cleanup_pending": document.get("cleanup_pending", 0),
                "receipt": document.get("receipt")}

    def _save(self, document):
        folder = paths.session_dir(document["session"]) / "cleanup"
        folder.mkdir(exist_ok=True)
        _plain(folder)
        target = folder / (document["plan_id"] + ".json")
        temporary = folder / (document["plan_id"] + ".tmp")
        # A unique plan id; no symlink or existing temporary may be followed.
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        # ``atomic.replace``, not ``os.replace``: a scanner or indexer holding
        # the fresh temporary for a few milliseconds makes the rename a
        # ``WinError 5`` on Windows, and a plan whose save raises leaves the
        # cleanup pending (claunch-4iggu.1). ``_write_schedule`` above lands in
        # the same window and takes the same retry.
        atomic.replace(temporary, target)
        return str(target)

    def apply(self, session, token, only=None):
        """Delete every ready row of a plan, or just the rows ``only`` names.

        ``only`` is a list of positions in the plan's ``items``. A caller never
        names a path: a row is chosen by where it sits in the daemon's own
        plan, so a request cannot widen the set of files it can reach. A whole
        apply spends the plan; a partial one keeps it for the rows it did not
        touch, so the reader can delete another row without walking every file
        again. Every row still passes the ownership, fingerprint and evidence
        checks before anything is deleted.
        """
        repo, scratch, root = self._context(session)
        with self._plans_lock:
            plan = self.plans.get(token)
            if not plan or plan["session"] != session or time.time() - plan["created_at"] >= 600:
                raise CleanupError("unknown, expired or foreign plan; request a new plan")
            chosen = _chosen_rows(plan["items"], only)
            if only is None:
                self.plans.pop(token)
        # Recompute ownership and candidates before any deletion.
        allowed = {str(p): why for p, why in self._candidates(session, scratch, root, repo)}
        document = {**plan, "items": [dict(row) for row in plan["items"]]}
        document["receipt"] = self._save(document)  # failure prevents every deletion
        attempted = [document["items"][index] for index in chosen]
        taken = 0
        for row in attempted:
            if row["status"] != "ready":
                continue
            path = Path(row["path"])
            try:
                if str(path) not in allowed:
                    raise CleanupError("ownership or candidate changed")
                current = self._item(path, repo, allowed[str(path)])
                if (current["status"] != "ready" or current.get("fingerprint") != row["fingerprint"]
                        or current.get("head") != row.get("head")):
                    raise CleanupError(current.get("reason", "artifact changed since plan"))
                row["status"] = "deleting"
                self._save(document)  # intent and evidence survive a crash
                if row["kind"] == "worktree":
                    # The one removal (claunch-t9ska.4, .3), without force as
                    # before: a change stays, a link inside goes as itself.
                    from .. import worktree_remove

                    done = worktree_remove.remove(repo, path, explicit=True)
                    if done["state"] != worktree_remove.REMOVED:
                        raise OSError(done["reason"] or done["state"])
                else:
                    import shutil
                    _unlink_links(path)
                    # Read-only git fixture objects are a recorded failure, not
                    # a reason to change permissions or retry through another tool.
                    shutil.rmtree(path)
                row["status"] = "removed"
                taken += 1
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                row.update(status="cleanup_pending",
                           reason=str(exc) + open_files.exhaustion_note(exc))
            self._save(document)  # stop on recording failure before another item
        # The counts describe this call, so a row apply does not report the
        # rows it left alone as pending, and a row an earlier call already
        # took is not counted as removed twice (``taken``).
        document["removed"] = taken
        document["cleanup_pending"] = sum(r["status"] != "removed" for r in attempted)
        self._save(document)
        if only is not None:
            with self._plans_lock:
                standing = self.plans.get(token)
                if standing is not None:
                    standing["items"] = [dict(row) for row in document["items"]]
        # A direct apply served whatever the schedule was waiting for; leaving
        # it would have the clock replan work that just ran. A row apply drops
        # it for the same reason: the reader is choosing rows by hand, and the
        # clock would replan the whole plan over that choice.
        if self._schedule_record(session):
            self.unschedule(session, "applied directly")
        return document


def _chosen_rows(items, only):
    """The positions in ``items`` an apply covers.

    ``only`` comes from a reader who named rows of the plan. Anything else --
    an index the plan does not have, a string, a bool, the same position twice
    -- is refused instead of guessed at: a deletion cannot be undone, so an
    ambiguous request deletes nothing.
    """
    if only is None:
        return list(range(len(items)))
    if isinstance(only, (str, bytes)) or not isinstance(only, (list, tuple)):
        raise CleanupError("rows must be a list of plan item positions")
    chosen = []
    for value in only:
        # ``type(...) is int`` also keeps True/False out: they are positions
        # 1 and 0 to ``int()``, which would delete a row nobody named.
        if type(value) is not int or not 0 <= value < len(items):
            raise CleanupError("rows must be plan item positions")
        if value in chosen:
            raise CleanupError("rows names the same item twice")
        chosen.append(value)
    if not chosen:
        raise CleanupError("rows must name at least one item")
    return chosen
