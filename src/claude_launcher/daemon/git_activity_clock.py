"""The leader checkout's git activity, posted to a fixed thread (claunch-llc2m).

A person watching a leader wants to know when the checkout it drives moves:
a branch switched, a merge landed, a pull or a push. The leader's own wording
cannot be the source -- an agent forgets a line, a stopped leader writes
nothing, and a person or another tool running git in the same folder is not
the leader at all. git already keeps that record: every move of a ref is a
reflog entry. This clock reads it.

Every ``git_activity_interval`` seconds, for each session that drives an
``improv-leader-v2`` run (the candidate set of :mod:`.merge_status`, the same
one the landing audit uses), it reads the new reflog entries of

* ``HEAD`` of the session's checkout -- ``checkout``, ``merge``, ``pull``,
  ``rebase`` (the finished rebase only), ``reset``, ``commit`` and
  ``cherry-pick``;
* the remote-tracking refs this checkout pushes to -- the ``update by
  push`` entries, which are what a push leaves behind locally. Fetches move
  the same refs; they are not activity of the checkout and are left out.

Remote-tracking refs and their reflogs live in the repository's common git
directory: every linked worktree of the repository writes to the same ones.
So the clock reads only the refs of branches this checkout had checked out --
the ``@{upstream}`` and ``@{push}`` of the current branch and of each branch
a ``checkout`` entry of this pass names, plus every ref the previous pass
read (one pass more, so a push just before a switch is not lost) -- and a
push entry counts only when this checkout's ``HEAD`` held the pushed commit
at or before the push (its HEAD reflog has that sha no later than the push
entry's time). A push by another worktree of a commit the leader pulls
later is therefore not the leader's push; the pull is posted as a pull.

Known limits: a push to a ref other than the current branch's upstream or
push target (``git push origin other``, ``HEAD:refs/heads/x``) and a push
from a detached HEAD are not recorded; reflog times are whole seconds, so a
push by another worktree and the leader's pull of it in the same second
cannot be ordered and that push counts as the leader's.

and posts one message per pass into the session's thread titled
:data:`TITLE` -- the first open one, or a new one when there is none. The
thread belongs to the leader session and the message is written on its
authority, so it is the session's own message and the dashboard shows it as a
notice card (``threads.store`` counts agent messages for the rail).

What has been read is kept in ``<daemon dir>/git-activity.json``: per
(session, checkout), the newest reflog entry seen of each ref. A checkout seen
for the first time is only recorded -- its history is not posted, or a long
reflog would become hundreds of notices -- and after a daemon restart the pass
continues from the recorded entry, so nothing is posted twice and nothing that
happened while the daemon was down is lost (up to :data:`DEPTH` entries per
ref). An entry the reflog no longer holds (expired, rewritten) is treated like
a first sight of that ref.

``daemon.git_activity_clock`` (default on) turns the pass off;
``daemon.git_activity_interval`` is its period in seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import store as cfg_store
from . import paths, pools

log = logging.getLogger("claunch.daemon.git_activity_clock")

#: The workflow whose sessions are watched.
LEADER_WORKFLOW = "improv-leader-v2"
#: The fixed title of the thread the activity goes to.
TITLE = "git 활동 기록"
#: Seconds between passes, and the first pass's delay after boot.
TICK = 30.0
INITIAL = 20.0
#: Reflog entries read per ref per pass. More than this between two passes
#: (or while the daemon was down) keeps the newest DEPTH.
DEPTH = 50
#: Seconds one git call may take.
GIT_TIMEOUT = 15.0
#: The state file's name in the daemon directory.
STATE_FILE = "git-activity.json"

_SEP = "\x1f"
_SELECTOR = re.compile(r"@\{(\d+)\}$")


def _positive(value: Any, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    if number != number or number <= 0 or number == float("inf"):
        return fallback
    return number


def config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The clock's settings from the daemon block (read live on every pass)."""
    cfg = cfg_store.daemon_config() if cfg is None else cfg
    return {
        "enabled": bool(cfg.get("git_activity_clock", True)),
        "interval": _positive(cfg.get("git_activity_interval"), TICK),
    }


# --------------------------------------------------------------------------- #
# reading git (subprocess; no state)
# --------------------------------------------------------------------------- #
def _git(cwd: str, *args: str) -> Optional[str]:
    """``git -C cwd args`` stdout, or None when git fails."""
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, timeout=GIT_TIMEOUT,
            encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def reflog(cwd: str, ref: str, depth: int = DEPTH) -> List[Dict[str, Any]]:
    """The newest ``depth`` reflog entries of ``ref``, newest first:
    ``{at, sha, subject}`` where ``at`` is the entry's own time (unix
    seconds), ``sha`` the value the ref moved to. A ref with no reflog, or a
    git that fails, gives ``[]``."""
    out = _git(cwd, "log", "-g", "--date=unix", f"-n{int(depth)}",
               f"--format=%gd{_SEP}%H{_SEP}%gs", ref, "--")
    if not out:
        return []
    entries: List[Dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split(_SEP, 2)
        if len(parts) != 3:
            continue
        m = _SELECTOR.search(parts[0])
        if not m:
            continue
        entries.append({"at": int(m.group(1)), "sha": parts[1].strip(), "subject": parts[2].strip()})
    return entries


def push_refs(cwd: str, branches: List[str]) -> List[str]:
    """The remote-tracking refs the local ``branches`` track or push to
    (``%(upstream)`` and ``%(push)`` of each), in one git call. A branch
    that does not exist, or has neither, gives nothing."""
    names = sorted({b for b in branches if b})
    if not names:
        return []
    out = _git(cwd, "for-each-ref", f"--format=%(upstream){_SEP}%(push)",
               *[f"refs/heads/{b}" for b in names])
    refs: List[str] = []
    for line in (out or "").splitlines():
        for ref in line.split(_SEP):
            ref = ref.strip()
            if ref.startswith("refs/remotes/") and ref not in refs:
                refs.append(ref)
    return refs


_CHECKOUT = re.compile(r"checkout: moving from (.+) to (.+)$")


def checkout_branches(entries: List[Dict[str, Any]]) -> List[str]:
    """The names a list of HEAD entries' ``checkout`` subjects move from and
    to (a detached sha among them names no branch and is dropped later by
    :func:`push_refs`)."""
    names: List[str] = []
    for e in entries:
        m = _CHECKOUT.match(e.get("subject") or "")
        if m:
            names.extend([m.group(1).strip(), m.group(2).strip()])
    return names


def pushed_here(push: Dict[str, Any], head: List[Dict[str, Any]]) -> bool:
    """Whether this checkout's HEAD held ``push``'s commit at or before the
    push: a HEAD reflog entry with that sha no later than the push entry."""
    return any(e["sha"] == push["sha"] and e["at"] <= push["at"] for e in head)


def current_branch(cwd: str) -> str:
    """The checked-out branch's short name, or ``""`` when HEAD is detached
    or unreadable."""
    out = _git(cwd, "symbolic-ref", "-q", "--short", "HEAD")
    return (out or "").strip()


# --------------------------------------------------------------------------- #
# classifying (pure)
# --------------------------------------------------------------------------- #
def classify(ref: str, subject: str) -> Optional[str]:
    """The kind of activity a reflog entry records, or None when it is not
    one this clock reports.

    ``HEAD`` entries: checkout, merge (``commit (merge)`` is a merge finished
    by hand), pull, rebase (finish only -- the start and each pick are steps of
    the same rebase), reset, commit, cherry-pick. A remote-tracking ref's entry
    counts only as a push (``update by push``)."""
    s = subject.strip()
    if ref != "HEAD":
        return "push" if s.startswith("update by push") else None
    if s.startswith("checkout:"):
        return "checkout"
    if s.startswith("merge ") or s.startswith("commit (merge)"):
        return "merge"
    if s.startswith("pull"):
        # ``pull --rebase`` leaves (start), one (pick) per commit and (finish);
        # the pull is the finish, as for a rebase.
        head = s.split(":", 1)[0]
        if "(" in head and "(finish)" not in head:
            return None
        return "pull"
    if s.startswith("rebase") and "(finish)" in s.split(":", 1)[0]:
        return "rebase"
    if s.startswith("reset:"):
        return "reset"
    if s.startswith("cherry-pick"):
        return "cherry-pick"
    if s.startswith("commit"):
        return "commit"
    return None


def _key(entry: Dict[str, Any]) -> List[Any]:
    return [entry["at"], entry["sha"], entry["subject"]]


def _with_old(entries: List[Dict[str, Any]], upto: int) -> List[Dict[str, Any]]:
    """``entries[:upto]`` oldest first, each with ``old``: the value the ref
    held before it (the next older entry's), ``""`` when the reflog has none."""
    fresh = []
    for j, e in enumerate(entries[:upto]):
        fresh.append({**e, "old": entries[j + 1]["sha"] if j + 1 < len(entries) else ""})
    return list(reversed(fresh))


def new_entries(entries: List[Dict[str, Any]], seen: Optional[List[Any]], *,
                born: bool = False) -> Tuple[List[Dict[str, Any]], bool]:
    """The entries newer than ``seen`` (a stored :func:`_key`), oldest first,
    and whether ``seen`` was found.

    ``seen`` None is a ref with no recorded position. In a checkout met for
    the first time nothing is new (its history is not replayed). ``born``
    says the checkout was already watched and this ref had no reflog then --
    a remote-tracking ref gets its first entry from the first fetch or push
    after a clone -- so every entry it has now is new. A ``seen`` the reflog no
    longer holds (expired, rewritten) is re-based on the newest entry, and
    nothing is posted rather than replaying an unknown stretch."""
    if seen is None:
        return (_with_old(entries, len(entries)), False) if born else ([], False)
    for i, entry in enumerate(entries):
        if _key(entry) == list(seen):
            return _with_old(entries, i), True
    return [], False


def _short(sha: str) -> str:
    return (sha or "")[:9]


def _ref_name(ref: str) -> str:
    return ref[len("refs/remotes/"):] if ref.startswith("refs/remotes/") else ref


def describe(event: Dict[str, Any]) -> str:
    """One markdown line for an event: time, kind, what moved."""
    stamp = time.strftime("%H:%M:%S", time.localtime(event["at"]))
    kind = event["kind"]
    subject = event.get("subject") or ""
    head = f"- {stamp} **{kind}**"
    if kind == "push":
        return (f"{head} `{_ref_name(event['ref'])}` "
                f"{_short(event.get('old')) or '?'} → {_short(event['sha'])}")
    if kind == "checkout":
        m = _CHECKOUT.match(subject)
        if m:
            return f"{head} `{m.group(1)}` → `{m.group(2)}` (HEAD {_short(event['sha'])})"
    moved = f"{_short(event.get('old')) or '?'} → {_short(event['sha'])}"
    return f"{head} {moved} — {subject}"


def message(cwd: str, branch: str, head: str, events: List[Dict[str, Any]]) -> str:
    """The thread message for one pass of one checkout."""
    where = f"`{cwd}`"
    if branch:
        where += f" · 브랜치 `{branch}`"
    if head:
        where += f" @ {_short(head)}"
    lines = [where] + [describe(e) for e in events]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #
class State:
    """``{"<session>\\t<cwd>": {"refs": {ref: key}, "thread": tid, "at":
    unix seconds of the pass}}`` in one JSON file, rewritten whole (it is
    small: a few refs per leader)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else paths.daemon_dir() / STATE_FILE
        self._lock = threading.Lock()

    def load(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: Dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True),
                           encoding="utf-8")
            os.replace(tmp, self.path)


def leader_checkouts(manager, mesh=None, *,
                     runs_of: Optional[Callable[..., Any]] = None) -> List[Dict[str, str]]:
    """``[{session, cwd}]`` for every session of this daemon that drives an
    ``improv-leader-v2`` run. Called off the event loop: it reads run state."""
    from . import merge_status

    if runs_of is None:
        cache: Dict[str, List[str]] = {}

        def runs_of(cwd: str, session: str) -> List[Dict[str, Any]]:
            return merge_status.leader_runs(cwd, session, cache, workflow=LEADER_WORKFLOW)

    out: List[Dict[str, str]] = []
    for cand in merge_status.session_candidates(manager, mesh):
        cwd = cand.get("cwd") or ""
        if not cwd:
            continue
        if any(r.get("workflow") == LEADER_WORKFLOW for r in runs_of(cwd, cand["session"])):
            out.append({"session": cand["session"], "cwd": cwd})
    return out


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
class Clock:
    """One pass every ``git_activity_interval`` seconds (``pools.background``:
    git and the thread store are blocking calls). ``last`` keeps the pass's
    record for a reader that asks (tests)."""

    def __init__(self, manager=None, mesh=None, *, threads=None, cfg=None,
                 leaders: Optional[Callable[[], List[Dict[str, str]]]] = None,
                 state: Optional[State] = None,
                 interval: Optional[float] = None, initial: Optional[float] = None):
        self.manager = manager
        self.mesh = mesh
        self.threads = threads
        self.cfg = cfg
        self.leaders = leaders
        self.state = state or State()
        self.interval = interval
        self.initial = initial if initial is not None else INITIAL
        self.task: Optional[asyncio.Task] = None
        self.last: Optional[Dict[str, Any]] = None

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.get_running_loop().create_task(
                self._run(), name="git-activity-clock")

    async def shutdown(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        if self.initial > 0:
            await asyncio.sleep(self.initial)
        while True:
            try:
                self.last = await pools.background(self.pass_once)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- one bad pass must not end the clock
                log.exception("git activity pass failed")
            await asyncio.sleep(self.interval or config(self.cfg)["interval"])

    # -- one pass -----------------------------------------------------------
    def pass_once(self) -> Dict[str, Any]:
        """Read every leader checkout's reflogs, post what is new, save the
        positions. Never raises for one checkout's failure."""
        record: Dict[str, Any] = {"at": time.time(), "skipped": "", "posted": {}, "errors": {}}
        if not config(self.cfg)["enabled"]:
            record["skipped"] = "git_activity_clock is off"
            return record
        if self.threads is None:
            record["skipped"] = "no thread store"
            return record
        leaders = self.leaders() if self.leaders else leader_checkouts(self.manager, self.mesh)
        data = self.state.load()
        changed = False
        for leader in leaders:
            session, cwd = leader["session"], leader["cwd"]
            key = f"{session}\t{cwd}"
            entry = data.get(key) if isinstance(data.get(key), dict) else {}
            started = int(time.time())
            try:
                events, refs = self._scan(cwd, entry.get("refs") or {}, known=key in data,
                                          since=entry.get("at"))
            except Exception as exc:  # noqa: BLE001 -- a broken checkout does not stop the rest
                log.warning("git activity: reading %s failed: %s", cwd, exc)
                record["errors"][key] = str(exc)
                continue
            if events:
                try:
                    tid = self._post(session, cwd, events, entry.get("thread"))
                except Exception as exc:  # noqa: BLE001 -- kept unposted; the next pass retries
                    log.warning("git activity: posting for %s failed: %s", session, exc)
                    record["errors"][key] = str(exc)
                    continue
                record["posted"][key] = [e["kind"] for e in events]
            else:
                tid = entry.get("thread")
            new = {"refs": refs, "thread": tid, "at": started}
            if data.get(key) != new:
                data[key] = new
                changed = True
        if changed:
            self.state.save(data)
        return record

    def _scan(self, cwd: str, seen: Dict[str, Any], *, known: bool,
              since: Any = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """The new events of ``cwd`` (oldest first) and the refs' new
        positions. ``known``: the checkout was recorded by an earlier pass;
        ``since``: that pass's start (unix seconds), the bound for a
        remote-tracking ref read for the first time."""
        events: List[Dict[str, Any]] = []
        refs: Dict[str, Any] = {}
        head = reflog(cwd, "HEAD")
        if head:
            fresh, _found = new_entries(head, seen.get("HEAD"), born=known and "HEAD" not in seen)
            for e in fresh:
                kind = classify("HEAD", e["subject"])
                if kind:
                    events.append({**e, "ref": "HEAD", "kind": kind})
            refs["HEAD"] = _key(head[0])
            branches = [current_branch(cwd), *checkout_branches(fresh)]
        else:
            if "HEAD" in seen:
                refs["HEAD"] = seen["HEAD"]
            branches = [current_branch(cwd)]
        wanted = push_refs(cwd, branches)
        # A ref the previous pass read is read once more, then dropped when
        # nothing names it: a push right before a switch is still seen.
        for ref in [*wanted, *[r for r in seen if r != "HEAD" and r not in wanted]]:
            entries = reflog(cwd, ref)
            if not entries:
                if ref in seen and ref in wanted:
                    refs[ref] = seen[ref]
                continue
            if ref in seen:
                fresh, _found = new_entries(entries, seen[ref])
            elif known and isinstance(since, (int, float)):
                fresh = [e for e in new_entries(entries, None, born=True)[0] if e["at"] >= since]
            else:
                fresh = []
            for e in fresh:
                if classify(ref, e["subject"]) == "push" and pushed_here(e, head):
                    events.append({**e, "ref": ref, "kind": "push"})
            if ref in wanted:
                refs[ref] = _key(entries[0])
        events.sort(key=lambda e: (e["at"], 0 if e["ref"] == "HEAD" else 1))
        return events, refs

    def _thread(self, session: str, remembered: Optional[str]) -> str:
        """The session's open thread titled :data:`TITLE`: the remembered one
        while it is still open and still so titled, else the newest such open
        thread, else a new one."""
        listing = self.threads.list(session, closed=False)
        mine = [t for t in listing.get("threads") or [] if t.get("title") == TITLE]
        for t in mine:
            if t.get("id") == remembered:
                return t["id"]
        if mine:
            return mine[0]["id"]
        res = self.threads.open(session, session, TITLE)
        return res["thread"]["id"]

    def _post(self, session: str, cwd: str, events: List[Dict[str, Any]],
              remembered: Optional[str]) -> str:
        tid = self._thread(session, remembered)
        text = message(cwd, current_branch(cwd), (reflog(cwd, "HEAD", 1) or [{}])[0].get("sha", ""),
                       events)
        self.threads.post(session, tid, text)
        return tid


def install(app, manager, mesh=None) -> Clock:
    """The clock for this daemon, with the app's thread store (read when the
    first pass runs, so the order of installation does not matter)."""

    class _AppThreads:
        def __getattr__(self, name):
            return getattr(app["threads"], name)

    clock = Clock(manager, mesh, threads=_AppThreads())
    app["git_activity_clock"] = clock
    return clock
