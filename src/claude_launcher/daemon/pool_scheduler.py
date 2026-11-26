"""The test worker pool's scheduler: window queue requests to worker leases
(claunch-i5bqz.4, docs/test-worker-pool.md section 10).

The registry (``daemon/worker_pool.py``) hands out leases to workers; this
module decides which waiting test runs go there, and carries their results
back. It is a borrower of this daemon's own window (``daemon/window.py``):
a request lent to the pool is a borrowed waiter, so it keeps its place in the
queue, blocks nothing behind it, and its client waits for the remote result
exactly as for a run another machine borrowed (``test_window._await_borrowed``,
``replay_remote``, ``tools/sweep.py``'s ``_remote_run``). Nothing on the
client side knows the pool exists.

When a request goes (user decisions on claunch-i5bqz.4):

* a sweep or a sweep shard goes to a worker first: when a worker can take it,
  :meth:`PoolScheduler.wants` answers at acquisition and the request is lent
  instead of granted here. A sweep that queued before a worker was free is
  lent at the next tick.
* a targeted run stays here first: only one that has waited
  ``pool_targeted_after`` seconds in the queue is lent.
* a request goes only as a commit: a clean tree whose HEAD is a real commit
  (no snapshot commit is made), run from the checkout's top, with no
  ``@file`` argument (a shard's files travel as ``files``).

What is owed before a worker may fetch it: the commit must be on the remote.
When no remote-tracking ref contains the recorded head, the session's branch
is pushed under the same name -- ``<head>:refs/heads/<branch>``, the head the
request recorded, never ``HEAD`` -- with ``GIT_TERMINAL_PROMPT=0`` and a time
limit, never forced. A detached HEAD, a protected branch (``master``/
``main``), a refused or timed-out push: the request runs here, and why is
kept on its window entry (``pool.refused``). A pushed branch is not deleted.

What brings a request back to its place in the window queue: a lease the
worker released, a lease reclaimed for silence or revoked with its worker, a
worker that could not prepare the run (``outcome: error``), or no worker
taking the job within ``pool_claim_timeout``. Each counts as an attempt; at
``pool_max_attempts`` the request runs here.

The scheduler is off for a request whose client set ``CLAUNCH_WINDOW_POOL=0``
(``borrow_info.pool`` false), for every request while ``pool_schedule`` or
``pool_enabled`` is false, and -- the default on a daemon with no approved
worker -- whenever no worker can take it: acquisition is then what it was.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from .. import atomic, store, workspaces
from . import worker_pool

log = logging.getLogger("claunch.daemon.pool_scheduler")

#: The borrower name a loan carries until a worker takes its lease.
POOL_MACHINE = "pool"
#: What of a worker's output the window keeps (window_borrow.OUTPUT_TAIL).
OUTPUT_TAIL = 256 * 1024
GIT_TIMEOUT = 60.0
#: Seconds between the window beats kept up while a push runs: the window
#: revokes a borrow silent for window_borrow_timeout (60 s by default), as
#: long as pool_push_timeout.
PREPARE_BEAT = 10.0

#: ``job.origin.by`` of the jobs this scheduler offers.
ORIGIN_BY = "window"

DEFAULTS = {
    "schedule": True,
    "targeted_after": 120.0,
    "max_attempts": 2,
    "claim_timeout": 120.0,
    "push_remote": "origin",
    "push_protected": ["master", "main"],
    "push_timeout": 60.0,
    "require_platform": {},
}


def _num(value, default: float, *, floor: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out >= floor else default


def settings(doc: Optional[dict] = None) -> dict:
    """The scheduler's daemon settings (``store.DAEMON_DEFAULTS`` ``pool_*``), live."""
    cfg = store.daemon_config(doc)
    base = worker_pool.settings(doc)
    protected = cfg.get("pool_push_protected", DEFAULTS["push_protected"])
    required = cfg.get("pool_require_platform") or {}
    return {
        "enabled": base["enabled"],
        "heartbeat": base["heartbeat"],
        "schedule": bool(cfg.get("pool_schedule", DEFAULTS["schedule"])),
        "targeted_after": _num(cfg.get("pool_targeted_after"), DEFAULTS["targeted_after"]),
        "max_attempts": int(_num(cfg.get("pool_max_attempts"), DEFAULTS["max_attempts"], floor=1)),
        "claim_timeout": _num(cfg.get("pool_claim_timeout"), DEFAULTS["claim_timeout"], floor=1),
        "push_remote": str(cfg.get("pool_push_remote") or DEFAULTS["push_remote"]),
        "push_protected": [str(b) for b in protected] if isinstance(protected, list) else [],
        "push_timeout": _num(cfg.get("pool_push_timeout"), DEFAULTS["push_timeout"], floor=1),
        "require_platform": dict(required) if isinstance(required, dict) else {},
    }


def _ts(value) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _workspace_of(toplevel: str) -> Optional[str]:
    ws = workspaces.owning(toplevel)
    return ws.name if ws is not None else None


class Refused(Exception):
    """This request cannot go to the pool; it runs here, for this reason."""


def _git(top: str, *args: str, timeout: float = GIT_TIMEOUT, env: Optional[dict] = None):
    return subprocess.run(["git", "-C", top, *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          env=env)


def _out(top: str, *args: str) -> Optional[str]:
    try:
        proc = _git(top, *args)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


class PoolScheduler:
    """One per daemon (``app["pool_scheduler"]``). ``window`` is the
    ``WindowManager``; ``pool`` the ``WorkerPool``. ``config``, ``clock`` and
    ``workspace_of`` (a checkout's top -> workspace name) are injectable for
    tests."""

    def __init__(self, window, pool, *, state_path: Optional[Path] = None,
                 config: Optional[Callable[[], dict]] = None,
                 clock: Callable[[], float] = time.time,
                 workspace_of: Callable[[str], Optional[str]] = _workspace_of,
                 instance: Optional[str] = None) -> None:
        self.window = window
        self.pool = pool
        self.config = config or settings
        self.clock = clock
        self.workspace_of = workspace_of
        self.instance = getattr(window, "_instance", "") if instance is None else instance
        self.state_path = Path(state_path) if state_path is not None \
            else Path(pool.path).parent / "scheduler.json"
        #: grant_id -> {token, state: lent|offered, job_id?, kind?, since, offered?}
        self.loans: Dict[str, dict] = {}
        #: grant_id -> attempts given back so far
        self.attempts: Dict[str, int] = {}
        #: grant_id -> worker ids that released it (claunch-i5bqz.8): its next
        #: job excludes them, and capacity does not count them for it
        self.released_by: Dict[str, List[str]] = {}
        #: grant_id -> workspace, from wants() to the lent() that follows it
        self._wanted: Dict[str, Optional[str]] = {}
        self._wake: Optional[asyncio.Event] = None
        self._busy: Optional[asyncio.Lock] = None
        self._load()

    # ---- persistence ---------------------------------------------------- #

    def _load(self) -> None:
        try:
            doc = json.loads(atomic.read_text(self.state_path))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("pool scheduler: unreadable %s, starting empty", self.state_path)
            return
        if isinstance(doc, dict):
            self.loans = {k: v for k, v in (doc.get("loans") or {}).items() if isinstance(v, dict)}
            self.attempts = {k: int(v) for k, v in (doc.get("attempts") or {}).items()
                             if isinstance(v, int)}
            self.released_by = {k: [str(w) for w in v]
                                for k, v in (doc.get("released_by") or {}).items()
                                if isinstance(v, list)}

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"version": 1, "loans": self.loans, "attempts": self.attempts,
                           "released_by": self.released_by}, ensure_ascii=False)
        with atomic.scratch(self.state_path) as tmp:
            tmp.write_text(data, encoding="utf-8")
            atomic.replace(tmp, self.state_path)

    # ---- which requests, which workers ---------------------------------- #

    def active(self) -> bool:
        cfg = self.config()
        return bool(cfg["enabled"] and cfg["schedule"])

    @staticmethod
    def kind_of(entry: dict) -> str:
        info = entry.get("borrow_info") or {}
        if info.get("files"):
            return "shard"
        return "sweep" if entry.get("cls") == "sweep" else "targeted"

    def ineligible(self, entry: dict) -> Optional[str]:
        """Why ``entry`` may not go to the pool, or None."""
        info = entry.get("borrow_info") or {}
        if not info:
            return "the client sent no commit to run"
        if info.get("pool") is False:
            return "the client opted out (CLAUNCH_WINDOW_POOL=0)"
        if (entry.get("instance") or "") != (self.instance or ""):
            return "another daemon instance's request"
        if entry.get("verdict") or entry.get("detached_at"):
            return "not waiting for a run"
        if (entry.get("pool") or {}).get("refused"):
            return entry["pool"]["refused"]
        if self.attempts.get(entry.get("grant_id") or "", 0) >= self.config()["max_attempts"]:
            return "the pool gave it back too often"
        if info.get("dirty"):
            return "the tree has uncommitted changes"
        if not info.get("head") or not info.get("tree") or not info.get("toplevel"):
            return "no commit recorded"
        if info.get("rel_cwd"):
            return "it runs from a subdirectory of the checkout"
        args = info.get("pytest_args")
        if args is None:
            return "its arguments name paths outside the repository"
        if any(str(a).startswith("@") for a in args) and not info.get("files"):
            return "its arguments are read from a file"
        if self.workspace_of(str(info["toplevel"])) is None:
            return "its repository is no registered workspace"
        return None

    def capacity(self, workspace: str, exclude: "Sequence[str]" = ()) -> int:
        """Leases the pool could start now for ``workspace``, less the jobs
        already offered and not yet taken, and the requests lent in this pass
        and not offered yet (``lent``): without them one pass lends every
        due request against the same free lease."""
        required = self.config()["require_platform"] or None
        free = 0
        for rec in self.pool.workers.values():
            if rec.get("status") != "approved" or self.pool.liveness(rec) != "online":
                continue
            if rec["worker_id"] in exclude:
                continue  # it released this request (claunch-i5bqz.8)
            if workspace not in (rec.get("workspaces") or []):
                continue
            if (rec.get("policy_state") or {}).get("eligible") is False:
                continue
            if not worker_pool.platform_matches(rec.get("platform") or {}, required):
                continue
            total = int(((rec.get("budget") or {}).get("total")) or 1)
            busy = sum(1 for lease in self.pool.leases.values()
                       if lease["worker_id"] == rec["worker_id"] and lease["state"] == "active")
            free += max(0, total - busy)
        waiting = sum(1 for jid in self.pool._queue
                      if (self.pool.jobs.get(jid) or {}).get("workspace") == workspace)
        lent = sum(1 for loan in self.loans.values()
                   if loan.get("state") == "lent" and loan.get("workspace") == workspace)
        return free - waiting - lent

    def _can_take(self, entry: dict) -> bool:
        if self.ineligible(entry) is not None:
            return False
        workspace = self.workspace_of(str(entry["borrow_info"]["toplevel"]))
        return workspace is not None and self.capacity(
            workspace, self.released_by.get(str(entry["grant_id"])) or ()) > 0

    # ---- the window's router ------------------------------------------- #

    def wants(self, entry: dict) -> Optional[str]:
        """At acquisition: lend this new request to the pool? A sweep or a
        shard a worker can take now (worker first); never a targeted run."""
        if not self.active() or entry.get("cls") != "sweep":
            return None
        if not self._can_take(entry):
            return None
        # lent() follows with the token (window.acquire, no await between).
        self._wanted[str(entry["grant_id"])] = self.workspace_of(
            str(entry["borrow_info"]["toplevel"]))
        return POOL_MACHINE

    def lent(self, grant_id: str, token: str) -> None:
        self.loans[grant_id] = {"token": token, "state": "lent", "since": self.clock(),
                                "workspace": self._wanted.pop(grant_id, None)}
        self._save()
        if self._wake is not None:
            self._wake.set()

    # ---- the registry's hooks ------------------------------------------- #

    @staticmethod
    def ours(job: dict) -> bool:
        """Offered by this scheduler. Anyone else's job (a test, a later
        offerer) is left to whoever offered it: its result is not acked here."""
        return (job.get("origin") or {}).get("by") == ORIGIN_BY

    def _loan_of(self, job: dict) -> "tuple[Optional[str], Optional[dict]]":
        gid = str((job.get("origin") or {}).get("grant_id") or "")
        loan = self.loans.get(gid)
        if loan is None or loan.get("job_id") != job.get("job_id"):
            return gid, None
        return gid, loan

    def on_requeue(self, job: dict) -> None:
        """A lease ended without a result: the request goes back to its place
        in the window queue (not the registry's)."""
        if not self.ours(job):
            return
        gid, loan = self._loan_of(job)
        if loan is None:
            self.pool.withdraw(job["job_id"])
            return
        ended = [lease for lease in self.pool.leases.values() if lease["job_id"] == job["job_id"]]
        last = max(ended, key=lambda lease: lease.get("issued") or 0) if ended else {}
        worker = (self.pool.workers.get(last.get("worker_id") or "") or {}).get("name") or "?"
        if last.get("state") == "released" and last.get("worker_id"):
            gone = self.released_by.setdefault(gid, [])
            if last["worker_id"] not in gone:
                gone.append(last["worker_id"])
        self.give_back(gid, f"lease {last.get('state') or 'ended'} on worker {worker}")

    def on_done(self, job: dict) -> None:
        self._deliver(job)

    def _deliver(self, job: dict) -> None:
        if not self.ours(job):
            return
        job_id = job["job_id"]
        gid, loan = self._loan_of(job)
        body = self.pool.result_body(job_id)
        if loan is None:
            # Nobody waits for it here any more (given back, answered,
            # cancelled): the result is nobody's.
            self.pool.ack(job_id)
            return
        if body is None or body.get("outcome") == "error":
            tail = str((body or {}).get("output_tail") or "")[-200:].strip()
            worker = (body or {}).get("worker") or "?"
            self.give_back(gid, f"worker {worker} could not run it" + (f": {tail}" if tail else ""))
            self.pool.ack(job_id)
            return
        remote = self.remote_result(job, body)
        verdict = self.window.borrow_result(gid, loan["token"], remote)
        if verdict == "unkept":
            return  # the window could not write it; pending_results again next tick
        self.pool.ack(job_id)
        self.loans.pop(gid, None)
        self.attempts.pop(gid, None)
        self.released_by.pop(gid, None)
        self._save()

    @staticmethod
    def remote_result(job: dict, body: dict) -> dict:
        """A worker's result in the shape a borrowed run's result has
        (``window_borrow.BorrowRunner``), plus who ran it."""
        outcome = body.get("outcome")
        counts = body.get("counts") or {}
        code = body.get("exit_code")
        if not isinstance(code, int) or isinstance(code, bool):
            code = 0 if outcome == "passed" else (2 if outcome == "timeout" else 1)
        platform = body.get("platform") or {}
        worker = body.get("worker") or "?"
        output = str(body.get("output_tail") or "")
        window_result = {"outcome": {"passed": "passed", "failed": "failed",
                                     "timeout": "interrupted"}.get(outcome, "error"),
                         "exit_code": code, "duration": body.get("duration")}
        for key in ("passed", "failed", "errors", "skipped"):
            if isinstance(counts.get(key), int):
                window_result[key] = counts[key]
        return {
            "exit_code": code,
            "output": output[-OUTPUT_TAIL:],
            "output_truncated": len(output) >= OUTPUT_TAIL,
            "junit": body.get("junit"),
            "window_result": window_result,
            "machine": f"pool:{worker}",
            "platform": worker_pool.platform_key(platform),
            "python": platform.get("python"),
            "duration": body.get("duration"),
            "recipe": "commit",
            "tree": body.get("tree") or job.get("tree"),
            "argv": ["python", "-m", "pytest", *(job.get("args") or [])],
            "worker": worker,
            "worker_id": body.get("worker_id"),
            "pool": {"job_id": job["job_id"], "kind": job.get("kind"),
                     "platform": platform, "outcome": outcome},
        }

    # ---- giving a request back ------------------------------------------ #

    def give_back(self, grant_id: str, reason: str, *, count: bool = True) -> None:
        """Back to its place in the window queue; one attempt more."""
        loan = self.loans.pop(grant_id, None)
        if loan is None:
            return
        job_id = loan.get("job_id")
        if job_id:
            self.pool.withdraw(job_id)
        self.window.borrow_release(grant_id, loan["token"], f"pool: {reason}")
        note: dict = {"last": reason}
        if count:
            self.attempts[grant_id] = self.attempts.get(grant_id, 0) + 1
            note["attempts"] = self.attempts[grant_id]
            if self.attempts[grant_id] >= self.config()["max_attempts"]:
                note["refused"] = f"given back {note['attempts']} time(s); last: {reason}"
        self.window.pool_note(grant_id, note)
        self._save()
        log.info("pool scheduler: %s back in the window queue (%s)", grant_id, reason)

    def refuse(self, grant_id: str, reason: str) -> None:
        """It runs here: no push, nothing for a worker to fetch."""
        loan = self.loans.pop(grant_id, None)
        if loan is not None:
            self.window.borrow_release(grant_id, loan["token"], f"pool: {reason}")
        self.window.pool_note(grant_id, {"refused": reason})
        self._save()
        log.info("pool scheduler: %s runs here (%s)", grant_id, reason)

    # ---- making the job -------------------------------------------------- #

    def prepare(self, info: dict) -> dict:
        """The commit's place on the remote, pushing the branch when it has
        none. Blocking (git): run off the loop. Raises :class:`Refused`."""
        cfg = self.config()
        top, head, tree = str(info["toplevel"]), str(info["head"]), str(info["tree"])
        if _out(top, "rev-parse", "--verify", "-q", f"{head}^{{tree}}") != tree:
            raise Refused(f"{head[:12]} is not the commit of tree {tree[:12]}")
        remote = cfg["push_remote"]
        if _out(top, "remote", "get-url", remote) is None:
            raise Refused(f"the repository has no remote {remote!r}")
        # The branch recorded when the request was made (claunch-i5bqz.10);
        # a client from before the field leaves it out, and then the
        # checkout's current branch stands in.
        if "branch" in info:
            branch = str(info["branch"]) if info["branch"] else None
        else:
            branch = _out(top, "symbolic-ref", "-q", "--short", "HEAD") or None
        moved = branch is not None and _git(
            top, "merge-base", "--is-ancestor", head, f"refs/heads/{branch}").returncode != 0
        listed = _out(top, "for-each-ref", "--contains", head, "--format=%(refname)",
                      f"refs/remotes/{remote}/") or ""
        prefix = f"refs/remotes/{remote}/"
        on_remote = [r[len(prefix):] for r in listed.splitlines()
                     if r.startswith(prefix) and r[len(prefix):] != "HEAD"]
        if on_remote:
            return {"ref": branch if branch in on_remote else on_remote[0], "pushed": None}
        if branch is None:
            raise Refused(f"{head[:12]} is on no remote and HEAD is detached: no branch to push")
        if moved:
            # The branch went on without this commit (a reset, another line):
            # pushing ``head`` under its name would move it back.
            raise Refused(f"{head[:12]} is on no remote and {branch} no longer contains it")
        if branch in cfg["push_protected"]:
            raise Refused(f"{head[:12]} is on no remote and {branch} is a protected branch")
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        try:
            proc = _git(top, "push", remote, f"{head}:refs/heads/{branch}",
                        timeout=cfg["push_timeout"], env=env)
        except subprocess.TimeoutExpired:
            raise Refused(f"push of {branch} to {remote} timed out "
                          f"after {cfg['push_timeout']:.0f}s") from None
        except OSError as exc:
            raise Refused(f"push of {branch} failed: {exc}") from None
        if proc.returncode != 0:
            said = " ".join((proc.stderr or proc.stdout or "").split())[-240:]
            raise Refused(f"push of {branch} to {remote} refused: {said}")
        log.info("pool scheduler: pushed %s as %s/%s", head[:12], remote, branch)
        return {"ref": branch, "pushed": branch}

    def job_for(self, entry: dict, attempt: int, ref: str) -> dict:
        info = entry["borrow_info"]
        required = self.config()["require_platform"]
        job = {
            "job_id": f"{entry['grant_id']}.{attempt}",
            "kind": self.kind_of(entry),
            "workspace": self.workspace_of(str(info["toplevel"])),
            "commit": info["head"],
            "tree": info["tree"],
            "ref": ref,
            "args": [str(a) for a in info.get("pytest_args") or [] if not str(a).startswith("@")],
            "origin": {"by": ORIGIN_BY, "grant_id": entry["grant_id"], "attempt": attempt,
                       "label": entry.get("label") or ""},
        }
        if info.get("files"):
            job["files"] = list(info["files"])
        if isinstance(info.get("shard"), dict):
            job["shard"] = dict(info["shard"])
        if required:
            job["require_platform"] = dict(required)
        if self.released_by.get(entry["grant_id"]):
            job["exclude_workers"] = list(self.released_by[entry["grant_id"]])
        return job

    # ---- the loop -------------------------------------------------------- #

    def _entries(self) -> Dict[str, dict]:
        return {e["grant_id"]: e for e in self.window.borrowable()}

    def _due(self, entry: dict, now: float) -> bool:
        if entry.get("cls") == "sweep":
            return True
        since = _ts(entry.get("enqueued_at"))
        return since is not None and now - since >= self.config()["targeted_after"]

    async def run_once(self) -> None:
        """One pass: results in, loans kept alive, new loans made, lent
        requests pushed and offered."""
        if self._busy is None:
            self._busy = asyncio.Lock()
        async with self._busy:
            await self._pass()

    async def _pass(self) -> None:
        for job in self.pool.pending_results():
            self._deliver(job)
        cfg = self.config()
        now = self.clock()
        entries = self._entries()
        # Keep each loan alive in the window; drop the ones nobody waits for.
        for gid, loan in list(self.loans.items()):
            job = self.pool.jobs.get(loan.get("job_id") or "") or {}
            lease = next((x for x in self.pool.leases.values()
                          if x["job_id"] == job.get("job_id") and x["state"] == "active"), None)
            worker = (self.pool.workers.get(lease["worker_id"]) or {}).get("name") if lease else None
            phase = f"pool:{lease.get('phase') or 'leased'}" if lease else f"pool:{loan['state']}"
            verdict = self.window.borrow_beat(gid, loan["token"], phase,
                                              machine=f"pool:{worker}" if worker else "")
            if verdict != "ok":
                self.loans.pop(gid, None)
                if loan.get("job_id"):
                    self.pool.withdraw(loan["job_id"])
                self._save()
                continue
            if loan["state"] == "offered" and job.get("state") == "queued" \
                    and now - float(loan.get("offered") or now) > cfg["claim_timeout"]:
                self.give_back(gid, f"no worker took it within {cfg['claim_timeout']:.0f}s")
        # Forget attempts of requests that left the queue.
        stale = [g for g in set(self.attempts) | set(self.released_by) if g not in entries]
        for gid in stale:
            self.attempts.pop(gid, None)
            self.released_by.pop(gid, None)
        if stale:
            self._save()
        if self.active():
            for gid, entry in entries.items():
                if gid in self.loans or entry.get("borrow"):
                    continue
                if not self._due(entry, now) or not self._can_take(entry):
                    continue
                lent = self.window.borrow(gid, POOL_MACHINE)
                if lent.get("ok"):
                    self.loans[gid] = {"token": lent["token"], "state": "lent", "since": now,
                                       "workspace": self.workspace_of(
                                           str(entry["borrow_info"]["toplevel"]))}
                    self._save()
        # Push and offer what was lent.
        for gid, loan in list(self.loans.items()):
            if loan["state"] != "lent":
                continue
            entry = self._entries().get(gid)
            if entry is None:
                self.loans.pop(gid, None)
                self._save()
                continue
            why = self.ineligible(entry)
            if why is not None:
                self.refuse(gid, why)
                continue
            try:
                placed = await self._beating(gid, loan, asyncio.to_thread(
                    self.prepare, entry["borrow_info"]))
            except Refused as exc:
                self.refuse(gid, str(exc))
                continue
            if self.loans.get(gid) is not loan:
                continue  # answered or given back while git ran
            # The window may have revoked the borrow (or the waiter left)
            # while git ran: then the request is no longer the pool's.
            if self.window.borrow_beat(gid, loan["token"], "pool:offering") != "ok":
                self.loans.pop(gid, None)
                self._save()
                log.info("pool scheduler: %s left the pool before its offer", gid)
                continue
            attempt = self.attempts.get(gid, 0) + 1
            job = self.job_for(entry, attempt, placed["ref"])
            try:
                job_id = self.pool.offer(job)
            except ValueError as exc:
                self.refuse(gid, f"the registry refused the job: {exc}")
                continue
            loan.update(state="offered", job_id=job_id, kind=job["kind"],
                        offered=self.clock(), ref=placed["ref"], pushed=placed["pushed"])
            self._save()
            self.window.borrow_beat(gid, loan["token"], "pool:offered")

    async def _beating(self, gid: str, loan: dict, work):
        """Await ``work``, beating the loan's borrow meanwhile."""
        task = asyncio.ensure_future(work)
        while True:
            done, _ = await asyncio.wait({task}, timeout=PREPARE_BEAT)
            if done:
                return task.result()
            if self.loans.get(gid) is loan:
                self.window.borrow_beat(gid, loan["token"], "pool:pushing")

    async def loop(self) -> None:
        self._wake = asyncio.Event()
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 -- one bad pass must not end the loop
                log.exception("pool scheduler: pass failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.config()["heartbeat"])
            except asyncio.TimeoutError:
                pass
            self._wake.clear()


def install(app) -> Optional[PoolScheduler]:
    """Wire the scheduler between ``app["window"]`` and ``app["worker_pool"]``."""
    window = app.get("window")
    pool = app.get("worker_pool")
    if window is None or pool is None:
        return None
    sched = PoolScheduler(window, pool)
    pool.on_done = sched.on_done
    pool.on_requeue = sched.on_requeue
    window.pool_router = sched
    app["pool_scheduler"] = sched

    async def start(app_) -> None:
        app_["pool_scheduler_task"] = asyncio.ensure_future(sched.loop())

    async def stop(app_) -> None:
        task = app_.get("pool_scheduler_task")
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return sched
