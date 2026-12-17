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

Where a request goes (user decisions on claunch-i5bqz.24): one ordered list of
slots -- ``local`` and the workers' ids, ``pool_dispatch_order``; empty means
local first, then the workers in registration order, and a worker the list
does not name follows it -- for every kind of run (sweep, shard, targeted).
:meth:`PoolScheduler.place` walks the list and the request takes the first slot
with room for it, without waiting; a full slot is skipped. At acquisition
:meth:`PoolScheduler.wants` answers (``local_free``: the window could grant the
request now); a request that queued because no slot had room is placed again at
every tick. A request the pool may not take (:meth:`PoolScheduler.ineligible`)
runs here whatever the list says. Each placement keeps the slots it looked at
and why each was taken or skipped (``decisions``, ``entry["pool"]["order"]``).

* a request goes only as a commit its client reported as a measuring ref
  (``borrow_info["ref"]``, ``claude_launcher.pool_ref``): HEAD of a clean
  tree, else a snapshot commit of the working directory. A request without
  one, one run from a subdirectory of the checkout, or one with an ``@file``
  argument (a shard's files travel as ``files``) runs here.

What is owed before a worker may fetch it: the commit must be on the remote.
Only when a worker is to run the request, its measuring commit is pushed under
``refs/claunch/pool/<job id>`` -- ``<commit>:<that ref>``, never forced, with
``GIT_TERMINAL_PROMPT=0`` and a time limit; no branch of the user's is pushed.
The remote is ``pool_remotes`` {workspace: remote, "*": the rest}: the
workspace's entry, else ``"*"``, else ``origin`` (claunch-r1u0c), and the
job carries the remote's name
and URL (``push``, userinfo off) so a worker whose own remote is another
repository says both URLs when it cannot fetch the commit.
A refused or timed-out push: the request runs here, and why is kept on its
window entry (``pool.refused``). The ref is deleted when the job ends (a
result, a give-back, a cancel); a deletion that fails is retried, and a ref
no request or job accounts for any more is deleted by :meth:`sweep_refs` after
``pool_ref_grace`` seconds. Nothing outside ``refs/claunch/pool/`` and the
local ``refs/claunch/window/`` is ever deleted.

What brings a request back to its place in the window queue: a lease the
worker released, a lease reclaimed for silence or revoked with its worker, a
worker that could not prepare the run (``outcome: error``), or no worker
taking the job within ``pool_claim_timeout``. Each counts as an attempt; at
``pool_max_attempts`` the request runs here. A lease that ended
``checkout-failed`` -- the worker's checkout failed the same way in
``pool_checkout_repeat`` slots (claunch-efwmg) -- has the request run here at
once, and keeps that worker off every request of the same workspace and
commit for ``pool_checkout_fail_cooldown`` seconds (:attr:`PoolScheduler.cooldowns`).

The scheduler is off for a request whose client set ``CLAUNCH_WINDOW_POOL=0``
(``borrow_info.pool`` false), for every request while ``pool_schedule`` or
``pool_enabled`` is false, and -- the default on a daemon with no approved
worker -- whenever no worker can take it: acquisition is then what it was.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from .. import atomic, pool_ref, store, test_exec, test_tiers, workspaces
from . import pool_baseline, worker_pool
from . import window as window_mod

log = logging.getLogger("claunch.daemon.pool_scheduler")

#: The borrower name a loan carries until a worker takes its lease.
POOL_MACHINE = "pool"
#: The slot of this machine's own window in ``pool_dispatch_order``.
LOCAL = "local"
#: Placements kept for the page (``PoolScheduler.decisions``).
DECISIONS_KEPT = 200
#: What of a worker's output the window keeps (window_borrow.OUTPUT_TAIL).
OUTPUT_TAIL = 256 * 1024
GIT_TIMEOUT = 60.0
#: Seconds between the window beats kept up while a push runs: the window
#: revokes a borrow silent for window_borrow_timeout (60 s by default), as
#: long as pool_push_timeout.
PREPARE_BEAT = 10.0

#: ``job.origin.by`` of the jobs this scheduler offers.
ORIGIN_BY = "window"

#: what a baseline asked for by a targeted run runs: the whole suite under the
#: sweep's marker expression, whatever the targeted run selected
TARGETED_BASELINE_ARGS = ("-q", "-m", test_tiers.SWEEP_EXPR)

DEFAULTS = {
    "schedule": True,
    "dispatch_order": [],
    "max_attempts": 2,
    "baseline_retry_interval": 300.0,
    "claim_timeout": 120.0,
    "remotes": {},
    "push_protected": ["master", "main"],
    "push_timeout": 60.0,
    "require_platform": {},
    "ref_grace": 900.0,
    "ref_sweep": 300.0,
    "snapshot_untracked": True,
    "checkout_fail_cooldown": 3600.0,
}


def _num(value, default: float, *, floor: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out >= floor else default


def _order(value) -> List[str]:
    """``pool_dispatch_order`` as saved: its distinct words, in order; a value
    that is no list reads as empty."""
    out: List[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


#: the ``pool_remotes`` key of every workspace the mapping does not name
ANY_WORKSPACE = "*"
#: the remote of a workspace ``pool_remotes`` names neither itself nor by ``"*"``
FALLBACK_REMOTE = "origin"


def _remotes(value) -> Dict[str, str]:
    """``pool_remotes`` as saved: workspace name (or ``"*"``) -> remote name,
    the pairs whose both sides are non-empty text; a value that is no mapping
    reads as empty."""
    if not isinstance(value, dict):
        return {}
    return {k.strip(): v.strip() for k, v in value.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()}


def remote_of(remotes: Dict[str, str], workspace: Optional[str]) -> str:
    """The remote of ``workspace`` in a ``pool_remotes`` mapping: its own
    entry, else ``"*"``, else ``origin`` (claunch-r1u0c)."""
    return remotes.get(workspace or "") or remotes.get(ANY_WORKSPACE) or FALLBACK_REMOTE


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
        "dispatch_order": _order(cfg.get("pool_dispatch_order")),
        "max_attempts": int(_num(cfg.get("pool_max_attempts"), DEFAULTS["max_attempts"], floor=1)),
        "baseline_retry_interval": _num(cfg.get("pool_baseline_retry_interval"),
                                        DEFAULTS["baseline_retry_interval"], floor=1),
        "claim_timeout": _num(cfg.get("pool_claim_timeout"), DEFAULTS["claim_timeout"], floor=1),
        "remotes": _remotes(cfg.get("pool_remotes")),
        "push_protected": [str(b) for b in protected] if isinstance(protected, list) else [],
        "push_timeout": _num(cfg.get("pool_push_timeout"), DEFAULTS["push_timeout"], floor=1),
        "require_platform": dict(required) if isinstance(required, dict) else {},
        "ref_grace": _num(cfg.get("pool_ref_grace"), DEFAULTS["ref_grace"], floor=1),
        "ref_sweep": _num(cfg.get("pool_ref_sweep"), DEFAULTS["ref_sweep"], floor=1),
        "snapshot_untracked": bool(cfg.get("pool_snapshot_untracked",
                                           DEFAULTS["snapshot_untracked"])),
        "checkout_fail_cooldown": _num(cfg.get("pool_checkout_fail_cooldown"),
                                       DEFAULTS["checkout_fail_cooldown"], floor=1),
        "checkout_repeat": base["checkout_repeat"],
        "stall_timeout_checkout": base["stall_timeout_checkout"],
        **{field: base[field] for field in worker_pool.pool_logs.DEFAULTS},
    }


def _iso_at(ts) -> str:
    """A time as the UTC ISO string the window page shows."""
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _ts(value) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


#: toplevel -> (workspace name or None, resolved at); a checkout outside every
#: registered path (a delayed sweep's, under the session scratch) is attributed
#: through its git common dir, which costs a git call: remembered per top.
_OWNER_CACHE: "Dict[str, tuple]" = {}
_OWNER_CACHE_MAX = 512
_OWNER_MISS_TTL = 30.0
#: Seconds the attribution's git call may take: it runs on the event loop, so
#: a stuck checkout (a hung filesystem) is a miss, not a minute's stall.
_OWNER_GIT_TIMEOUT = 5.0


def _common_root(toplevel: str) -> Optional[str]:
    """The main checkout of the repository ``toplevel`` is a worktree of: the
    parent of its git common dir. None for a bare repository or no git."""
    try:
        proc = _git(toplevel, "rev-parse", "--path-format=absolute", "--git-common-dir",
                    timeout=_OWNER_GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None  # a miss: _workspace_of remembers it for _OWNER_MISS_TTL
    out = proc.stdout.strip() if proc.returncode == 0 else ""
    if not out:
        return None
    common = Path(out)
    return str(common.parent) if common.name == ".git" else None


def _workspace_of(toplevel: str) -> Optional[str]:
    """The workspace a checkout belongs to: the registered path it lives in,
    else the workspace whose repository it is a worktree of (a delayed sweep's
    checkout lives under the session scratch, outside every workspace path).

    Runs ``git rev-parse`` synchronously on the event loop (``wants`` and
    ``_pass``) for a checkout outside the registered paths only; a hit is
    cached, a miss (also a git call past ``_OWNER_GIT_TIMEOUT``) is asked again
    after ``_OWNER_MISS_TTL`` seconds."""
    ws = workspaces.owning(toplevel)
    if ws is not None:
        return ws.name
    now = time.time()
    hit = _OWNER_CACHE.get(toplevel)
    if hit is not None and (hit[0] is not None or now - hit[1] < _OWNER_MISS_TTL):
        return hit[0]
    root = _common_root(toplevel)
    owner = workspaces.owning(root) if root else None
    name = owner.name if owner is not None else None
    if len(_OWNER_CACHE) >= _OWNER_CACHE_MAX:
        _OWNER_CACHE.clear()
    _OWNER_CACHE[toplevel] = (name, now)
    return name


def _workspace_path(name: str) -> Optional[str]:
    ws = workspaces.get(name)
    return ws.path if ws is not None else None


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


def no_junit_reason(worker: str, body: dict) -> str:
    """Why a baseline result has no junit to read, by what the worker said of
    it (``junit_mode``, ``junit_bytes``; claunch-i5bqz.44). A worker from
    before those fields says nothing: its report is absent or unparsable, and
    one over the 4 MiB limit was one it dropped without a word."""
    mode, size = body.get("junit_mode"), body.get("junit_bytes")
    if mode == "dropped":
        return (f"worker {worker} could not send its junit report"
                + (f" ({size} bytes; the limit is {test_exec.JUNIT_MAX})" if size else "")
                + ": see the lease log")
    if mode in ("full", "minimal", "failed-only"):
        return f"worker {worker} sent a junit report ({mode}) that does not parse"
    if body.get("junit") is None:
        return (f"worker {worker} sent no junit report (it does not say why: a worker "
                f"that predates junit_mode drops a report over {test_exec.JUNIT_MAX} bytes "
                "unrecorded)")
    return f"worker {worker} sent a junit report that does not parse"


class PoolScheduler:
    """One per daemon (``app["pool_scheduler"]``). ``window`` is the
    ``WindowManager``; ``pool`` the ``WorkerPool``. ``config``, ``clock`` and
    ``workspace_of`` (a checkout's top -> workspace name) are injectable for
    tests."""

    def __init__(self, window, pool, *, state_path: Optional[Path] = None,
                 config: Optional[Callable[[], dict]] = None,
                 clock: Callable[[], float] = time.time,
                 workspace_of: Callable[[str], Optional[str]] = _workspace_of,
                 workspace_path: Callable[[str], Optional[str]] = _workspace_path,
                 instance: Optional[str] = None,
                 baselines: Optional[pool_baseline.BaselineStore] = None) -> None:
        self.window = window
        self.pool = pool
        self.config = config or settings
        self.clock = clock
        self.workspace_of = workspace_of
        self.workspace_path = workspace_path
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
        #: workers whose checkout of a commit failed (claunch-efwmg): {worker_id,
        #: workspace, commit, until, error}; no request of that workspace and
        #: commit goes to that worker before ``until``
        self.cooldowns: List[dict] = []
        #: grant_id -> {workspace, slot}, from wants() to the lent() that follows it
        self._wanted: Dict[str, dict] = {}
        #: the last placements, newest last (claunch-i5bqz.24): {at, grant_id,
        #: cls, kind, label, slot, slots}
        self.decisions: "collections.deque[dict]" = collections.deque(maxlen=DECISIONS_KEPT)
        #: per-platform known failures (claunch-i5bqz.5, daemon/pool_baseline.py)
        self.baselines = baselines if baselines is not None else pool_baseline.BaselineStore(
            Path(pool.path).parent / "baselines", clock=clock)
        #: (workspace, platform key) -> what a baseline of it runs, from the
        #: sweep or shard request that asked for one (wants/_pass to _baseline_pass)
        self._demand: Dict[tuple, dict] = {}
        #: remote refs whose job ended, still to delete: {ref, top, remote, since, tries}
        self.garbage: List[dict] = []
        #: local window ref -> the checkout it was made in, for the requests
        #: waiting now (a ref of a request that left is deleted)
        self._local: Dict[str, str] = {}
        #: (where, top, ref) -> when it was first seen with no request or job
        #: accounting for it; sweep_refs deletes it after ``pool_ref_grace``
        self._orphans: Dict[tuple, float] = {}
        self._swept_at = 0.0
        #: ``pool_remotes`` keys already warned about as no workspace's name
        self._warned_remote_keys: set = set()
        self._wake: Optional[asyncio.Event] = None
        self._busy: Optional[asyncio.Lock] = None
        self._cleaning: Optional[asyncio.Lock] = None
        self._cleanup_task: Optional[asyncio.Future] = None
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
            self.garbage = [g for g in (doc.get("garbage") or []) if isinstance(g, dict)
                            and g.get("ref") and g.get("top")]
            self.cooldowns = [c for c in (doc.get("cooldowns") or []) if isinstance(c, dict)
                              and c.get("worker_id") and isinstance(c.get("until"), (int, float))]

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"version": 1, "loans": self.loans, "attempts": self.attempts,
                           "released_by": self.released_by,
                           "garbage": self.garbage,
                           "cooldowns": self.cooldowns}, ensure_ascii=False)
        with atomic.scratch(self.state_path) as tmp:
            tmp.write_text(data, encoding="utf-8")
            atomic.replace(tmp, self.state_path)

    # ---- which requests, which workers ---------------------------------- #

    def active(self) -> bool:
        cfg = self.config()
        return bool(cfg["enabled"] and cfg["schedule"])

    @staticmethod
    def is_command(entry: dict) -> bool:
        """A ``claunch window run`` request (claunch-i5bqz.32): it carries a
        command that is not pytest, under ``command``, instead of
        ``pytest_args``."""
        return "command" in (entry.get("borrow_info") or {})

    @staticmethod
    def kind_of(entry: dict) -> str:
        info = entry.get("borrow_info") or {}
        if info.get("files"):
            return "shard"
        return "sweep" if entry.get("cls") == "sweep" else "targeted"

    # ---- checkout cooldowns (claunch-efwmg) ------------------------------ #

    @staticmethod
    def _commit_of(entry: dict) -> str:
        ref = (entry.get("borrow_info") or {}).get("ref")
        return str(ref.get("commit") or "") if isinstance(ref, dict) else ""

    def cooled(self, workspace: Optional[str], commit: str) -> Dict[str, dict]:
        """worker id -> its cooldown, for the workers that may not take a
        request of ``workspace`` at ``commit`` now. Expired ones are dropped."""
        now = self.clock()
        live = [c for c in self.cooldowns if float(c["until"]) > now]
        if len(live) != len(self.cooldowns):
            self.cooldowns = live
            self._save()
        return {str(c["worker_id"]): c for c in live
                if c.get("workspace") == workspace and c.get("commit") == commit and commit}

    def cool(self, worker_id: str, workspace: str, commit: str, error: str) -> None:
        """Keep ``worker_id`` off ``workspace`` at ``commit`` for
        ``pool_checkout_fail_cooldown`` seconds."""
        until = self.clock() + float(self.config()["checkout_fail_cooldown"])
        self.cooldowns = [c for c in self.cooldowns
                          if not (c.get("worker_id") == worker_id and c.get("workspace") == workspace
                                  and c.get("commit") == commit)]
        self.cooldowns.append({"worker_id": worker_id, "workspace": workspace, "commit": commit,
                               "until": until, "error": error[:400]})
        self._save()

    def excluded(self, entry: dict, workspace: Optional[str]) -> List[str]:
        """Workers that may not take ``entry``: those that released it
        (claunch-i5bqz.8) and those cooling down from a failed checkout of its
        commit (claunch-efwmg)."""
        out = list(self.released_by.get(str(entry.get("grant_id") or "")) or [])
        out += [w for w in self.cooled(workspace, self._commit_of(entry)) if w not in out]
        return out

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
        ref = info.get("ref")
        if not isinstance(ref, dict) or not ref.get("name") or not ref.get("commit") \
                or not ref.get("tree") or not info.get("toplevel"):
            return ("the client reported no measuring ref (CLAUNCH_WINDOW_REF=0, an older "
                    "client, or a snapshot that could not be made): nothing for a worker to fetch")
        if ref.get("untracked_total") and not self.config()["snapshot_untracked"]:
            return (f"its snapshot carries {ref['untracked_total']} untracked file(s) and "
                    "pool_snapshot_untracked is off")
        if info.get("rel_cwd"):
            return "it runs from a subdirectory of the checkout"
        if "command" in info:
            # claunch-i5bqz.32: whether a worker allows commands for the
            # workspace is the worker's gate (workspace_gate), not this one.
            if info["command"] is None:
                return ("its command cannot run on another machine: "
                        f"{info.get('command_why') or 'it is not portable'}")
            if self.workspace_of(str(info["toplevel"])) is None:
                return "its repository is no registered workspace"
            return None
        args = info.get("pytest_args")
        if args is None:
            return "its arguments name paths outside the repository"
        if any(str(a).startswith("@") for a in args) and not info.get("files"):
            return "its arguments are read from a file"
        if self.workspace_of(str(info["toplevel"])) is None:
            return "its repository is no registered workspace"
        return None

    def capacity(self, workspace: str, exclude: "Sequence[str]" = (), *,
                 command: bool = False) -> int:
        """Leases the pool could start now for ``workspace``, less the jobs
        already offered and not yet taken, and the requests lent in this pass
        and not offered yet (``lent``): without them one pass lends every
        due request against the same free lease."""
        free = 0
        for rec in self.pool.workers.values():
            if rec["worker_id"] in exclude:
                continue  # it released this request (claunch-i5bqz.8)
            if self.worker_gate(rec) is not None \
                    or self.workspace_gate(workspace, rec, command=command) is not None:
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

    @staticmethod
    def _width(rec: dict, kind: str) -> int:
        """Slots a lease of ``kind`` takes on ``rec``: the worker claims by
        width (``worker_process.lease_width``), not by lease count."""
        budget = rec.get("budget") or {}
        field = "sweep_width" if kind in ("sweep", "shard") else "targeted_width"
        return max(1, int(budget.get(field) or 1))

    def worker_free(self, rec: dict) -> int:
        """Slots of ``rec`` left, in the widths its claim counts: its total
        less the active leases, the jobs placed on it and not taken yet and
        the requests lent for it and not offered yet. A request of ``kind``
        fits when this is at least ``_width(rec, kind)``."""
        wid = rec["worker_id"]
        total = int(((rec.get("budget") or {}).get("total")) or 1)
        used = 0
        for lease in self.pool.leases.values():
            if lease["worker_id"] == wid and lease["state"] == "active":
                job = self.pool.jobs.get(lease["job_id"]) or {}
                used += self._width(rec, job.get("kind") or "targeted")
        for jid in self.pool._queue:
            job = self.pool.jobs.get(jid) or {}
            if wid in (job.get("only_workers") or ()):
                used += self._width(rec, job.get("kind") or "targeted")
        for loan in self.loans.values():
            if loan.get("state") == "lent" and loan.get("slot") == wid:
                used += self._width(rec, loan.get("kind") or "targeted")
        return total - used

    def slot_order(self) -> List[str]:
        """The slots in dispatch order: ``pool_dispatch_order`` (empty: local
        first), then the registered workers it does not name, in registration
        order, then local when the list left it out. A name that is no worker
        any more stays: ``place`` skips it and says so."""
        order = list(self.config()["dispatch_order"]) or [LOCAL]
        named = set(order)
        for rec in sorted(self.pool.workers.values(), key=lambda r: r.get("created") or 0):
            if rec["worker_id"] not in named:
                order.append(rec["worker_id"])
        if LOCAL not in named:
            order.append(LOCAL)
        return order

    def place(self, entry: dict, local_free: bool = False) -> dict:
        """Which slot takes ``entry``: ``{"slot": id or None, "slots": [...]}``.

        The first slot of :meth:`slot_order` with room for it; ``None`` when no
        slot has (it waits in the window queue and is placed again at the next
        tick). ``local_free``: the window could grant it here now. Each row of
        ``slots`` is ``{slot, name, code, why, taken}``: the slots it looked at
        and, after the one it took, the ones it did not reach."""
        gid = str(entry.get("grant_id") or "")
        why = self.ineligible(entry)
        if why is not None:
            return {"slot": LOCAL, "ineligible": why, "slots": [{
                "slot": LOCAL, "name": LOCAL, "code": "ineligible", "taken": True,
                "why": f"it cannot go to a worker: {why}"}]}
        workspace = self.workspace_of(str(entry["borrow_info"]["toplevel"]))
        cooled = self.cooled(workspace, self._commit_of(entry))
        exclude = self.excluded(entry, workspace)
        command = self.is_command(entry)
        shared = self.capacity(workspace, exclude, command=command)
        rows: List[dict] = []
        chosen: Optional[str] = None
        for slot in self.slot_order():
            row = {"slot": slot, "name": LOCAL if slot == LOCAL else slot, "code": "later",
                   "taken": False, "why": "an earlier slot took it"}
            rows.append(row)
            if chosen is not None:
                continue
            if slot == LOCAL:
                if local_free:
                    row.update(code="free", taken=True, why="the local window can grant it now")
                    chosen = slot
                else:
                    row.update(code="full", why="the local window cannot grant it now")
                continue
            rec = self.pool.workers.get(slot)
            if rec is None:
                row.update(code="unregistered", why="no worker with this id is registered")
                continue
            row["name"] = rec.get("name") or slot
            gate = self.worker_gate(rec) or self.workspace_gate(workspace, rec, command=command)
            if gate is not None:
                row.update(code=gate["code"], why=gate["text"])
            elif slot in cooled:
                row.update(code="checkout-failed", why=(
                    "the worker's checkout of this commit failed until "
                    f"{_iso_at(cooled[slot]['until'])}: {cooled[slot].get('error') or '?'}"))
            elif slot in exclude:
                row.update(code="released", why="the worker released this request or did not claim it within the claim timeout")
            elif shared <= 0 or self.worker_free(rec) < self._width(rec, self.kind_of(entry)):
                row.update(code="budget", why="the worker's slots are all in use")
            else:
                row.update(code="free", taken=True, why="the worker has room")
                chosen = slot
        return {"slot": chosen, "slots": rows}

    def dispatch_state(self) -> dict:
        """What ``GET /api/pool/dispatch`` answers (claunch-i5bqz.24): the
        configured order, the order in effect (``slot_order``) with each
        slot's name and, for a worker, why it takes nothing now, and the last
        placements, newest first."""
        slots = []
        for slot in self.slot_order():
            rec = self.pool.workers.get(slot) if slot != LOCAL else None
            row = {"slot": slot, "name": LOCAL if slot == LOCAL else (rec or {}).get("name")}
            if slot != LOCAL:
                row["registered"] = rec is not None
                row["unassignable"] = self.unassignable(rec) if rec is not None else []
            slots.append(row)
        return {"order": list(self.config()["dispatch_order"]), "slots": slots,
                "decisions": list(reversed(self.decisions))}

    def _record(self, entry: dict, placed: dict) -> None:
        self.decisions.append({
            "at": self.clock(), "grant_id": entry.get("grant_id"), "cls": entry.get("cls"),
            "kind": self.kind_of(entry), "label": entry.get("label") or "",
            "slot": placed["slot"], "slots": placed["slots"]})

    def worker_gate(self, rec: dict) -> "Optional[dict]":
        """Why ``rec`` takes no job at all now, or None: its status, its
        liveness, its own policy, ``pool_require_platform``. One place for
        ``capacity`` and for the page's per-worker reasons (claunch-i5bqz.23)."""
        if rec.get("status") != "approved":
            return {"code": "not_approved", "text": f"the worker is {rec.get('status')}"}
        if self.pool.liveness(rec) != "online":
            return {"code": "offline", "text": "the worker is offline (no recent heartbeat)"}
        state = rec.get("policy_state") or {}
        if state.get("eligible") is False:
            why = "; ".join(str(r) for r in state.get("reasons") or []) or "its policy refuses work now"
            return {"code": "policy", "text": f"the worker's policy refuses work now: {why}"}
        required = self.config()["require_platform"] or None
        if not worker_pool.platform_matches(rec.get("platform") or {}, required):
            return {"code": "platform", "text": "its platform does not match pool_require_platform"}
        return None

    def workspace_gate(self, workspace: str, rec: dict, *,
                       command: bool = False) -> "Optional[dict]":
        """Why ``rec`` takes no job of ``workspace``, or None: the workspace
        is not one it allows, or its platform's baseline is not ready.

        ``command`` (claunch-i5bqz.32): for a command that is not pytest, the
        operator must also allow commands for the workspace
        (``worker_pool.commands_allowed``). The pytest baseline is not
        asked of it: a command's result is its exit code, with no test ids to
        take a platform's known failures out of."""
        if workspace not in (rec.get("workspaces") or []):
            return {"code": "workspace", "text": f"the worker does not allow workspace {workspace}",
                    "workspace": workspace}
        if command:
            if not worker_pool.commands_allowed(rec, workspace):
                return {"code": "command",
                        "text": f"the worker does not allow commands for workspace {workspace}",
                        "workspace": workspace}
            return None
        if not self._baseline_ready(workspace, rec):
            return {"code": "baseline", "text": self._baseline_why(workspace, rec),
                    "workspace": workspace}
        return None

    def _baseline_why(self, workspace: str, rec: dict) -> str:
        """The baseline's state in a line, with the reason its run failed."""
        key = self._key(rec)
        run = (self.baselines.get(workspace, key) or {}).get("run") or {}
        state = run.get("state")
        if state == "failed":
            # No place named for the person's next step: the pool page puts the
            # run-again button on the worker's own row (claunch-i5bqz.29).
            return f"the baseline of {workspace} on {key} failed: {run.get('reason') or '?'}"
        if state == "running":
            return (f"the baseline of {workspace} on {key} is running (attempt "
                    f"{run.get('attempts')}) and is not ready")
        if state == "requested":
            return (f"the baseline of {workspace} on {key} waits for its next attempt"
                    + (f" (last: {run['reason']})" if run.get("reason") else ""))
        return f"no baseline of {workspace} on {key} yet"

    def _waiting_pytest_workspaces(self) -> set:
        """Workspaces with a waiting request a pool worker could take as a
        pytest run: a baseline reason for a pair with no record is reported
        for these only (claunch-7h20e). A command, an ineligible request or
        one already lent to a peer asks no baseline here."""
        out = set()
        for entry in self._entries().values():
            if entry.get("borrow") or self.is_command(entry) or self.ineligible(entry) is not None:
                continue
            top = str((entry.get("borrow_info") or {}).get("toplevel") or "")
            workspace = self.workspace_of(top) if top else None
            if workspace is not None:
                out.add(workspace)
        return out

    def unassignable(self, rec: dict) -> List[dict]:
        """Every reason ``rec`` is not taking work, for the worker page: the
        worker-wide one, or one per allowed workspace, and a full budget.
        A pair with no baseline record is listed only while a pool-eligible
        pytest request for its workspace waits (claunch-7h20e): a workspace
        whose requests are commands or that never sends pytest asks for no
        baseline and is not a reason."""
        why = self.worker_gate(rec)
        if why is not None:
            return [why]
        out = []
        key = self._key(rec)
        waiting: Optional[set] = None
        for workspace in rec.get("workspaces") or []:
            gate = self.workspace_gate(workspace, rec)
            if gate is not None:
                if gate["code"] == "baseline" and self.baselines.get(workspace, key) is None:
                    if waiting is None:
                        waiting = self._waiting_pytest_workspaces()
                    if workspace not in waiting:
                        continue
                out.append(gate)
        total = int(((rec.get("budget") or {}).get("total")) or 1)
        busy = sum(1 for lease in self.pool.leases.values()
                   if lease["worker_id"] == rec["worker_id"] and lease["state"] == "active")
        if busy >= total:
            out.append({"code": "budget", "text": f"its budget is in use ({busy}/{total})"})
        return out

    def waiting_reason(self, entry: dict, now: float) -> Optional[str]:
        """Why a request that waits here is not on its way to a worker, in one
        line for the window page (``entry["pool"]["why"]``); None when it is
        about to be lent (or is). Cheap: no git beyond the cached workspace
        attribution."""
        why = self.ineligible(entry)
        if why is not None:
            return why
        workspace = self.workspace_of(str(entry["borrow_info"]["toplevel"]))
        cooled = self.cooled(workspace, self._commit_of(entry))
        exclude = self.excluded(entry, workspace)
        required = self.config()["require_platform"] or None
        approved = [rec for rec in self.pool.workers.values()
                    if rec.get("status") == "approved"
                    and workspace in (rec.get("workspaces") or [])]
        allowing = [rec for rec in approved if rec["worker_id"] not in exclude]
        if not allowing:
            failed = [rec for rec in approved if rec["worker_id"] in cooled]
            if failed:
                rec = failed[0]
                return (f"the checkout of this commit failed on worker "
                        f"{rec.get('name') or rec['worker_id']} "
                        f"(kept off it until {_iso_at(cooled[rec['worker_id']]['until'])}): "
                        f"{cooled[rec['worker_id']].get('error') or '?'}")
            return f"no approved worker allows workspace {workspace}"
        command = self.is_command(entry)
        if command:
            allowing = [rec for rec in allowing
                        if worker_pool.commands_allowed(rec, workspace)]
            if not allowing:
                return (f"it is a command, not pytest, and no worker allows commands "
                        f"for workspace {workspace}")
        online = [rec for rec in allowing if self.pool.liveness(rec) == "online"]
        if not online:
            return "no allowed worker is online"
        usable = [rec for rec in online
                  if (rec.get("policy_state") or {}).get("eligible") is not False]
        if not usable:
            return "every online worker's policy refuses work now"
        usable = [rec for rec in usable
                  if worker_pool.platform_matches(rec.get("platform") or {}, required)]
        if not usable:
            return "no online worker matches pool_require_platform"
        unready = [] if command else \
            sorted({self._key(rec) for rec in usable if not self._baseline_ready(workspace, rec)})
        if unready and len(unready) == len(set(self._key(rec) for rec in usable)):
            return "waiting for the baseline of " + ", ".join(unready)
        if self.capacity(workspace, exclude, command=command) <= 0:
            return "every worker slot is busy"
        return None

    def route(self, entry: dict, held: bool = False) -> dict:
        """Where ``entry`` goes, for the window page's Holders and Queue rows
        (claunch-i5bqz.31): ``{"eligible": bool, ...}``.

        Not eligible: ``reason`` is what :meth:`ineligible` returned, as it is.
        Eligible: ``where`` is ``worker`` (``worker`` names it: the borrower,
        or the slot :meth:`place` last chose) or ``local``; a request that has
        neither says in ``reason`` why it waits (:meth:`waiting_reason`'s
        ``entry["pool"]["why"]``). Reads what the scheduler already keeps; the workspace
        attribution in :meth:`ineligible` may run ``git`` once for a checkout
        outside the registered paths (cached after), so call it off the loop."""
        why = self.ineligible(entry)
        if why is not None:
            return {"eligible": False, "reason": why}
        if held:
            return {"eligible": True, "where": "local"}
        borrow = entry.get("borrow") or {}
        if borrow:
            return {"eligible": True, "where": "worker", "worker": borrow.get("machine") or ""}
        note = entry.get("pool") or {}
        for row in note.get("order") or []:
            if row.get("taken"):
                if row.get("slot") == LOCAL:
                    return {"eligible": True, "where": "local"}
                return {"eligible": True, "where": "worker", "worker": row.get("name") or row.get("slot") or ""}
        route: dict = {"eligible": True, "where": None}
        if note.get("why"):
            route["reason"] = note["why"]
        return route

    def annotate(self, status: dict) -> dict:
        """``status`` (the window's ``status()``) with ``pool_route`` on every
        holder and queue entry; the entries themselves are copied."""
        out = dict(status)
        out["holders"] = [dict(e, pool_route=self.route(e, held=True)) for e in status.get("holders") or []]
        out["queue"] = [dict(e, pool_route=self.route(e)) for e in status.get("queue") or []]
        return out

    #: untracked names a request's row and a receipt list
    NOTED_UNTRACKED = 20

    @classmethod
    def _ref_note(cls, entry: dict) -> Optional[dict]:
        """What the page and the receipt say of the commit a request measures:
        a snapshot of the working directory or HEAD, and the untracked files
        the snapshot carries (claunch-i5bqz.19)."""
        ref = (entry.get("borrow_info") or {}).get("ref")
        if not ref:
            return None
        total = int(ref.get("untracked_total") or 0)
        return {"snapshot": bool(ref.get("snapshot")), "untracked_total": total,
                "untracked": list(ref.get("untracked") or [])[:cls.NOTED_UNTRACKED]}

    def _note_waiting(self, entries: dict, now: float) -> None:
        """Keep ``entry["pool"]["why"]`` (why a request waits here) and
        ``["ref"]`` (what it measures) current."""
        for gid, entry in entries.items():
            current = dict(entry.get("pool") or {})
            before = dict(current)
            ref = self._ref_note(entry)
            if ref is not None:
                current["ref"] = ref
            else:
                current.pop("ref", None)
            if gid not in self.loans and not entry.get("borrow"):
                if self.ineligible(entry) is None:
                    current["order"] = self.place(entry, False)["slots"]
                else:
                    current.pop("order", None)
                why = self.waiting_reason(entry, now)
                if why == current.get("refused"):
                    why = None  # the page shows ``refused`` already
                if why:
                    current["why"] = why
                else:
                    current.pop("why", None)
            if current != before:
                self.window.pool_note(gid, current or None)

    # ---- the window's router ------------------------------------------- #

    def wants(self, entry: dict, local_free: bool = False) -> Optional[str]:
        """At acquisition: lend this new request to the pool? The first slot
        of the dispatch order with room for it takes it (``place``): a worker
        slot means lent, local means the window grants it here as it would."""
        if not self.active():
            return None
        placed = self.place(entry, local_free)
        if any(r["slot"] != LOCAL and r["code"] != "later" for r in placed["slots"]):
            self._note_demand(entry)
        self._record(entry, placed)
        entry["pool"] = {**(entry.get("pool") or {}), "order": placed["slots"]}
        if placed["slot"] in (None, LOCAL):
            return None
        # lent() follows with the token (window.acquire, no await between).
        self._wanted[str(entry["grant_id"])] = {
            "workspace": self.workspace_of(str(entry["borrow_info"]["toplevel"])),
            "slot": placed["slot"], "kind": self.kind_of(entry)}
        return POOL_MACHINE

    def lent(self, grant_id: str, token: str) -> None:
        wanted = self._wanted.pop(grant_id, None) or {}
        self.loans[grant_id] = {"token": token, "state": "lent", "since": self.clock(),
                                "workspace": wanted.get("workspace"), "slot": wanted.get("slot"),
                                "kind": wanted.get("kind")}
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
        if (job.get("origin") or {}).get("by") == pool_baseline.ORIGIN_BY:
            self._baseline_retry(job, job.get("requeue_reason") or "its lease ended without a result")
            return
        if not self.ours(job):
            return
        gid, loan = self._loan_of(job)
        if loan is None:
            self.pool.withdraw(job["job_id"])
            return
        ended = [lease for lease in self.pool.leases.values() if lease["job_id"] == job["job_id"]]
        last = max(ended, key=lambda lease: lease.get("issued") or 0) if ended else {}
        worker = (self.pool.workers.get(last.get("worker_id") or "") or {}).get("name") or "?"
        if last.get("state") == "checkout-failed":
            # claunch-efwmg: another slot or worker of the same kind fails the
            # same way; the request runs here, and the worker is kept off
            # this commit for a while.
            error = str(last.get("checkout_error") or "?")
            if last.get("worker_id"):
                self.cool(str(last["worker_id"]), str(job.get("workspace") or ""),
                          str(job.get("commit") or ""), error)
            self.pool.withdraw(job["job_id"])
            self.refuse(gid, f"the checkout failed on worker {worker}: {error}")
            return
        if last.get("state") == "released" and last.get("worker_id"):
            gone = self.released_by.setdefault(gid, [])
            if last["worker_id"] not in gone:
                gone.append(last["worker_id"])
        self.give_back(gid, f"lease {last.get('state') or 'ended'} on worker {worker}")

    def on_done(self, job: dict) -> None:
        self._deliver(job)

    def on_stop(self, job: dict, action: str, reason: str) -> None:
        """A person ended the job (claunch-i5bqz.22, docs 4.5a): skip puts the
        request back in the window queue (an attempt more), reject has it run
        here, and a baseline job fails its platform's baseline either way —
        return does not come here (the lease was released, ``on_requeue``)."""
        why = f"stopped by a person ({action})" + (f": {reason}" if reason else "")
        if (job.get("origin") or {}).get("by") == pool_baseline.ORIGIN_BY:
            workspace, key, run = self._baseline_of(job)
            if run is None:
                # Another run holds the baseline now (a newer job_id) or it has
                # already ended: do not fail that one on this job's behalf.
                log.warning("pool scheduler: stopped baseline job %s has no run of "
                            "its own on %s/%s; left as it is",
                            job.get("job_id"), workspace, key)
                return
            self.baselines.fail(workspace, key, why)
            log.info("pool scheduler: baseline of %s on %s stopped by a person",
                     workspace, key)
            return
        if not self.ours(job):
            return
        gid, loan = self._loan_of(job)
        if loan is None:
            # Nobody waits for it here any more: the job is withdrawn and its
            # push, if the loan is gone, is one the ref sweep will find. Queue
            # its deletion when its checkout is known (review D2).
            self._discard_job_ref(job)
            return
        if action == "skip":
            self.give_back(gid, why)
        else:
            self.refuse(gid, why)

    def remote_for(self, workspace: Optional[str]) -> str:
        """The remote a workspace's measuring commits are pushed to (and its
        pool refs deleted from, its baselines read at): ``pool_remotes`` for
        that workspace name, else its ``"*"``, else ``origin`` (claunch-r1u0c)."""
        return remote_of(self.config().get("remotes") or {}, workspace)

    def warn_unknown_remote_keys(self, known: Optional["set"] = None) -> List[str]:
        """Log a warning, once per key, for a ``pool_remotes`` key (other than
        ``"*"``) that is no registered workspace's name: such a key never
        matches, and the workspace it was meant for pushes to the ``"*"``
        remote. Returns the keys warned about now."""
        keys = set((self.config().get("remotes") or {}).keys()) \
            - self._warned_remote_keys - {ANY_WORKSPACE}
        if not keys:
            return []
        if known is None:
            try:
                known = {ws.name for ws in workspaces.list_all()}
            except Exception:  # noqa: BLE001 -- a registry read error warns nothing
                return []
        unknown = sorted(keys - set(known))
        for key in unknown:
            log.warning("pool scheduler: pool_remotes names %r, which is no workspace "
                        "(known: %s); no push goes by that entry, the workspace it was "
                        "meant for pushes to %r",
                        key, ", ".join(sorted(known)) or "none",
                        remote_of(self.config().get("remotes") or {}, None))
        self._warned_remote_keys |= keys
        return unknown

    def _discard_job_ref(self, job: dict) -> None:
        """Queue the deletion of a stopped job's remote push: nothing accounts
        for it once its loan is gone (``sweep_refs`` would take it after
        ``pool_ref_grace``; this asks for it now). A job whose checkout is
        unknown is left to the sweep."""
        name = str(job.get("ref") or "")
        top = self.workspace_path(str(job.get("workspace") or ""))
        if name.startswith(pool_ref.POOL_PREFIX) and top:
            self._discard(name, top, self.remote_for(str(job.get("workspace") or "")))

    def _deliver(self, job: dict) -> None:
        if (job.get("origin") or {}).get("by") == pool_baseline.ORIGIN_BY:
            self._deliver_baseline(job)
            return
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
        if loan.get("measured"):
            remote.setdefault("pool", {})["ref"] = loan["measured"]
        self._judge(job, body, remote)
        verdict = self.window.borrow_result(gid, loan["token"], remote)
        if verdict == "unkept":
            return  # the window could not write it; pending_results again next tick
        self.pool.ack(job_id)
        self._forget(gid)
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
            "junit_mode": body.get("junit_mode"),
            "window_result": window_result,
            "machine": f"pool:{worker}",
            "platform": worker_pool.platform_key(platform),
            "python": platform.get("python"),
            "duration": body.get("duration"),
            "recipe": "commit",
            "tree": body.get("tree") or job.get("tree"),
            "argv": list(job["command"]) if job.get("command") is not None
            else ["python", "-m", "pytest", *(job.get("args") or [])],
            "worker": worker,
            "worker_id": body.get("worker_id"),
            "pool": {"job_id": job["job_id"], "kind": job.get("kind"),
                     "platform": platform, "outcome": outcome},
        }

    # ---- giving a request back ------------------------------------------ #

    def give_back(self, grant_id: str, reason: str, *, count: bool = True) -> None:
        """Back to its place in the window queue; one attempt more."""
        loan = self._forget(grant_id)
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
        """It runs here: its ref, if pushed, goes with the loan."""
        loan = self._forget(grant_id)
        if loan is not None:
            self.window.borrow_release(grant_id, loan["token"], f"pool: {reason}")
        self.window.pool_note(grant_id, {"refused": reason})
        self._save()
        log.info("pool scheduler: %s runs here (%s)", grant_id, reason)

    # ---- the refs of loans ------------------------------------------------ #

    @staticmethod
    def _measured(ref: dict) -> dict:
        """What a receipt says of the commit a worker ran."""
        return {"commit": ref.get("commit"), "tree": ref.get("tree"),
                "snapshot": bool(ref.get("snapshot")),
                "untracked_total": int(ref.get("untracked_total") or 0),
                "untracked": list(ref.get("untracked") or [])[:PoolScheduler.NOTED_UNTRACKED]}

    def _forget(self, grant_id: str) -> Optional[dict]:
        """End a loan: drop it, and queue the deletion of the remote ref its
        push made."""
        loan = self.loans.pop(grant_id, None)
        if loan is not None and loan.get("pushed") and loan.get("top"):
            self._discard(str(loan["pushed"]), str(loan["top"]), loan.get("remote"))
        return loan

    def _discard(self, name: str, top: str, remote: Optional[str] = None) -> None:
        """Queue the deletion of ``name`` from ``remote`` (the remote it was
        pushed to; unknown: the checkout's workspace's push remote)."""
        if not any(g["ref"] == name and g["top"] == top for g in self.garbage):
            remote = remote or self.remote_for(self.workspace_of(top))
            self.garbage.append({"ref": name, "top": top, "remote": remote,
                                 "since": self.clock(), "tries": 0})
            self._save()

    @staticmethod
    def _delete_remote(top: str, remote: str, name: str, timeout: float) -> bool:
        """Delete ``name`` (under ``refs/claunch/pool/`` only) from ``remote``.
        True when it is gone, also when it was never there. Blocking (git),
        touches no scheduler state: run off the loop."""
        if not name.startswith(pool_ref.POOL_PREFIX):
            return False
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        try:
            proc = _git(top, "push", remote, f":{name}", timeout=timeout, env=env)
        except (OSError, subprocess.TimeoutExpired):
            return False
        said = (proc.stderr or "") + (proc.stdout or "")
        return proc.returncode == 0 or "remote ref does not exist" in said \
            or "unable to delete" in said and "does not exist" in said

    async def _collect(self) -> None:
        """Delete the remote refs of ended jobs; a deletion that fails stays
        for the next pass (``sweep_refs`` takes what is left). The git runs
        off the loop and the garbage list is touched on it only, so a job that
        ends meanwhile adds to it undisturbed."""
        timeout = self.config()["push_timeout"]
        finished = []
        for item in list(self.garbage):
            remote = item.get("remote") or self.remote_for(self.workspace_of(item["top"]))
            done = await asyncio.to_thread(self._delete_remote, item["top"], remote,
                                           item["ref"], timeout)
            item["tries"] = int(item.get("tries") or 0) + 1
            if done:
                finished.append(item)
            elif item["tries"] >= 5:
                log.warning("pool scheduler: could not delete %s after %d tries; "
                            "the ref sweep takes it", item["ref"], item["tries"])
                finished.append(item)
        if finished:
            self.garbage = [g for g in self.garbage if not any(g is f for f in finished)]
        if finished or self.garbage:
            self._save()

    # ---- refs nobody accounts for (claunch-i5bqz.19) --------------------- #
    #
    # The scan runs git (a listing per repository and remote), so it runs off
    # the loop. What it reads of the scheduler is copied on the loop first
    # (:meth:`_plan`), and what it finds is recorded on the loop afterwards
    # (:meth:`_stamp`): the threads touch no dict the loop changes.

    def _candidate_tops(self) -> "List[tuple]":
        """(checkout, workspace name) of the repositories to look at: every
        workspace's registered path, and the checkout of a loan, a pending
        deletion or a request still waiting. Loop only."""
        out: "List[tuple]" = [(ws.path, ws.name) for ws in workspaces.list_all()]
        known = {top for top, _ in out}
        extra = [str(loan["top"]) for loan in self.loans.values() if loan.get("top")]
        extra += [g["top"] for g in self.garbage]
        extra += list(self._local.values())
        for top in extra:
            if top not in known:
                known.add(top)
                out.append((top, self.workspace_of(top)))
        return out

    def _live_refs(self) -> "tuple[set, set]":
        """(local window refs, remote pool refs) some request or job accounts
        for. Loop only."""
        local = set()
        for entry in self.window.borrowable():
            name = ((entry.get("borrow_info") or {}).get("ref") or {}).get("name")
            if name:
                local.add(str(name))
        remote = {str(loan["pushed"]) for loan in self.loans.values() if loan.get("pushed")}
        remote |= {g["ref"] for g in self.garbage}
        return local, remote

    def _plan(self) -> dict:
        """Everything a scan reads of the scheduler, copied. Loop only."""
        cfg = self.config()
        live_local, live_remote = self._live_refs()
        remotes = dict(cfg.get("remotes") or {})
        return {"remote": remote_of(remotes, None), "remotes": remotes,
                "timeout": cfg["push_timeout"],
                "grace": cfg["ref_grace"], "now": self.clock(),
                "live_local": live_local, "live_remote": live_remote,
                "tops": self._candidate_tops()}

    @staticmethod
    def _scan(plan: dict) -> List[dict]:
        """Every ``refs/claunch/window/*`` (local) and ``refs/claunch/pool/*``
        (remote) of the plan's repositories, each ``live`` (a request or job
        accounts for it) or ``orphan``. Blocking (git, one ls-remote per
        repository), reads only ``plan``: run off the loop."""
        seen: Dict[str, str] = {}
        tops: List[tuple] = []
        for top, workspace in plan["tops"]:
            if not Path(top).is_dir():
                continue
            root = _common_root(top) or top
            if root in seen:
                continue
            seen[root] = top
            tops.append((top, workspace))
        rows: List[dict] = []
        for top, workspace in tops:
            remote = remote_of(plan.get("remotes") or {}, workspace)
            for name in pool_ref.list_local(top):
                rows.append({"where": "local", "top": top, "workspace": workspace, "ref": name,
                             "state": "live" if name in plan["live_local"] else "orphan"})
            try:
                proc = _git(top, "ls-remote", remote, f"{pool_ref.POOL_PREFIX}*",
                            timeout=plan["timeout"],
                            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
            except (OSError, subprocess.TimeoutExpired):
                proc = None
            if proc is None or proc.returncode != 0:
                rows.append({"where": "remote", "top": top, "workspace": workspace, "ref": "",
                             "remote": remote, "state": "unreachable"})
                continue
            for line in proc.stdout.splitlines():
                sha, _, name = line.partition("\t")
                if name.startswith(pool_ref.POOL_PREFIX):
                    rows.append({"where": "remote", "top": top, "workspace": workspace,
                                 "ref": name, "sha": sha, "remote": remote,
                                 "state": "live" if name in plan["live_remote"] else "orphan"})
        return rows

    def _stamp(self, rows: List[dict], now: float) -> None:
        """Note when each orphan was first seen so, forget the ones that are
        gone, and put the age on the rows. Loop only."""
        present = set()
        for row in rows:
            key = (row["where"], row["top"], row["ref"])
            present.add(key)
            if row["state"] == "orphan":
                row["orphan_for"] = round(now - self._orphans.setdefault(key, now))
            else:
                self._orphans.pop(key, None)
        for key in [k for k in self._orphans if k not in present]:
            self._orphans.pop(key, None)

    async def refs_state(self) -> dict:
        """The refs of the known repositories and what accounts for each."""
        plan = self._plan()
        rows = await asyncio.to_thread(self._scan, plan)
        self._stamp(rows, plan["now"])
        return {"refs": rows, "grace": plan["grace"], "remote": plan["remote"]}

    def _live_now(self, row: dict) -> bool:
        """Whether a request or job accounts for the ref now: the scan is a
        few seconds old, and a request made or a push finished meanwhile
        (review G1). Loop only."""
        local, remote = self._live_refs()
        return row["ref"] in (local if row["where"] == "local" else remote)

    async def _delete_row(self, row: dict, plan: dict) -> str:
        """``deleted``, ``live`` (a request or job accounts for the ref now,
        nothing was tried) or ``failed`` (git did not delete it)."""
        if self._live_now(row):
            return "live"
        if row["where"] == "local":
            done = await asyncio.to_thread(pool_ref.delete_local, row["top"], row["ref"])
        else:
            done = await asyncio.to_thread(self._delete_remote, row["top"],
                                           row.get("remote") or plan["remote"],
                                           row["ref"], plan["timeout"])
        return "deleted" if done else "failed"

    async def sweep_refs(self) -> List[dict]:
        """Delete the refs nobody accounts for once they were seen so for
        ``pool_ref_grace`` seconds (a ref may be a push in flight). Returns
        the rows it deleted."""
        plan = self._plan()
        rows = await asyncio.to_thread(self._scan, plan)
        self._stamp(rows, plan["now"])
        deleted = []
        for row in rows:
            if row["state"] != "orphan" or row.get("orphan_for", 0) < plan["grace"]:
                continue
            if await self._delete_row(row, plan) == "deleted":
                self._orphans.pop((row["where"], row["top"], row["ref"]), None)
                deleted.append(row)
                log.info("pool scheduler: deleted orphan %s ref %s", row["where"], row["ref"])
        return deleted

    async def cleanup_refs(self, refs: "Optional[List[dict]]", *, apply: bool) -> dict:
        """A person's cleanup: ``refs`` ([{where, top, ref}]) or every orphan
        (``None``). A ref a request or job accounts for is refused, and so is
        one that is no pool ref. Without ``apply`` nothing is deleted and the
        answer says what would be."""
        plan = self._plan()
        rows = await asyncio.to_thread(self._scan, plan)
        self._stamp(rows, plan["now"])
        by_key = {(r["where"], r["top"], r["ref"]): r for r in rows if r["ref"]}
        if refs is None:
            chosen = [r for r in by_key.values() if r["state"] == "orphan"]
            refused: List[dict] = []
        else:
            chosen, refused = [], []
            for want in refs:
                row = by_key.get((want.get("where"), want.get("top"), want.get("ref")))
                if row is None:
                    refused.append(dict(want, why="no such pool ref"))
                elif row["state"] != "orphan":
                    refused.append(dict(want, why="a request or job still accounts for it"))
                else:
                    chosen.append(row)
        deleted = []
        if apply:
            for row in chosen:
                outcome = await self._delete_row(row, plan)
                if outcome == "deleted":
                    self._orphans.pop((row["where"], row["top"], row["ref"]), None)
                    deleted.append(row)
                elif outcome == "live":
                    refused.append(dict(row, why="a request or job accounts for it now"))
                else:
                    refused.append(dict(row, why="the deletion failed"))
        return {"applied": apply, "deleted" if apply else "would_delete": deleted if apply else chosen,
                "refused": refused}

    # ---- making the job -------------------------------------------------- #

    def prepare(self, info: dict, job_id: str) -> dict:
        """Put the request's measuring commit on the remote under
        ``refs/claunch/pool/<job id>``. Blocking (git): run off the loop.
        Raises :class:`Refused`."""
        cfg = self.config()
        top, ref = str(info["toplevel"]), info["ref"]
        commit, tree = str(ref["commit"]), str(ref["tree"])
        if _out(top, "rev-parse", "--verify", "-q", f"{commit}^{{tree}}") != tree:
            raise Refused(f"{commit[:12]} is not the commit of tree {tree[:12]}")
        remote = self.remote_for(self.workspace_of(top))
        if _out(top, "remote", "get-url", remote) is None:
            raise Refused(f"the repository has no remote {remote!r}")
        # Said to the worker (claunch-r1u0c): it fetches from a remote of its
        # own clone, and a name alike on both sides is no proof of one
        # repository. Credentials never leave: pool_ref.public_url.
        url = pool_ref.remote_url(top, remote, push=True) or ""
        name = pool_ref.pool_ref(job_id)
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        # claunch-r1mxf: a worker checks this commit out; its LFS objects
        # must be on the server before the ref is
        from .. import lfs_push
        try:
            lfs_push.ensure_objects(top, remote, commit,
                                    base_refs=(f"refs/remotes/{remote}/HEAD",
                                               f"refs/remotes/{remote}/master",
                                               f"refs/remotes/{remote}/main"),
                                    timeout=cfg["push_timeout"], env=env)
        except lfs_push.LfsPushError as exc:
            raise Refused(f"LFS objects of {commit[:12]} not uploaded to {remote}: "
                          f"{exc}") from None
        try:
            proc = _git(top, "push", remote, f"{commit}:{name}",
                        timeout=cfg["push_timeout"], env=env)
        except subprocess.TimeoutExpired:
            raise Refused(f"push of {name} to {remote} timed out "
                          f"after {cfg['push_timeout']:.0f}s") from None
        except OSError as exc:
            raise Refused(f"push of {name} failed: {exc}") from None
        if proc.returncode != 0:
            said = " ".join((proc.stderr or proc.stdout or "").split())[-240:]
            raise Refused(f"push of {name} to {remote} refused: {said}")
        log.info("pool scheduler: pushed %s as %s/%s (%s)", commit[:12], remote, name,
                 url or "no url")
        return {"ref": name, "pushed": name, "remote": remote, "url": url}

    def job_for(self, entry: dict, attempt: int, ref: str, slot: Optional[str] = None,
                push: Optional[dict] = None) -> dict:
        info = entry["borrow_info"]
        required = self.config()["require_platform"]
        job = {
            "job_id": f"{entry['grant_id']}.{attempt}",
            "kind": self.kind_of(entry),
            "workspace": self.workspace_of(str(info["toplevel"])),
            "commit": info["ref"]["commit"],
            "tree": info["ref"]["tree"],
            "ref": ref,
            "args": [str(a) for a in info.get("pytest_args") or [] if not str(a).startswith("@")],
            "origin": {"by": ORIGIN_BY, "grant_id": entry["grant_id"], "attempt": attempt,
                       "label": entry.get("label") or ""},
        }
        if push and push.get("url"):
            # where ``ref`` was pushed (claunch-r1u0c): the worker compares it
            # with the remote it fetches from and names both when they differ
            job["push"] = {"remote": str(push.get("remote") or ""),
                           "url": pool_ref.public_url(str(push["url"]))}
        command = self.is_command(entry)
        if command:
            # claunch-i5bqz.32: the worker runs this instead of pytest; it
            # carries no pytest arguments (``args`` stays empty) and is
            # matched only to a worker that allows commands (worker_pool._match).
            job["command"] = [str(w) for w in info["command"]]
        if info.get("judge"):
            job["origin"]["judge"] = True
        if info.get("files"):
            job["files"] = list(info["files"])
        if isinstance(info.get("shard"), dict):
            job["shard"] = dict(info["shard"])
        if required:
            job["require_platform"] = dict(required)
        exclude = self.excluded(entry, job["workspace"])
        # A worker whose platform has no ready baseline for this workspace
        # takes no job of it (claunch-i5bqz.5, d-pre).
        if not command:
            exclude += [wid for wid, rec in self.pool.workers.items()
                        if rec.get("status") == "approved" and wid not in exclude
                        and job["workspace"] in (rec.get("workspaces") or [])
                        and not self._baseline_ready(job["workspace"], rec)]
        if exclude:
            job["exclude_workers"] = exclude
        if slot and slot != LOCAL:
            job["only_workers"] = [slot]  # the slot the dispatch order chose
        return job

    # ---- per-platform baselines (claunch-i5bqz.5) ------------------------ #

    @staticmethod
    def _key(rec: dict) -> str:
        return worker_pool.platform_key(rec.get("platform") or {})

    def _baseline_ready(self, workspace: str, rec: dict) -> bool:
        return self.baselines.ready(workspace, self._key(rec)) is not None

    @staticmethod
    def baseline_args(info: dict) -> List[str]:
        """What a baseline asked for by this request runs: its arguments
        without the ``@file`` that names a shard's files, so a shard asks
        for the whole suite (pytest's configured ``testpaths``)."""
        return [str(a) for a in info.get("pytest_args") or [] if not str(a).startswith("@")]

    def _note_demand(self, entry: dict) -> None:
        """A request that a worker of a platform without a baseline for its
        workspace could take: ask for that baseline. A targeted run's
        arguments select some tests, so its baseline runs the whole suite:
        ``-m`` without a path argument, which leaves the paths to the
        workspace's own pytest ``testpaths`` (a workspace with no ``tests/``
        directory would fail a baseline that named it)."""
        if self.ineligible(entry) is not None or self.is_command(entry):
            return  # a command asks no pytest baseline (claunch-i5bqz.32)
        info = entry["borrow_info"]
        workspace = self.workspace_of(str(info["toplevel"]))
        if workspace is None:
            return
        required = self.config()["require_platform"] or None
        for rec in self.pool.workers.values():
            if rec.get("status") != "approved" or self.pool.liveness(rec) != "online":
                continue
            if workspace not in (rec.get("workspaces") or []):
                continue
            if not worker_pool.platform_matches(rec.get("platform") or {}, required):
                continue
            key = self._key(rec)
            if (workspace, key) in self._demand or self.baselines.get(workspace, key) is not None:
                continue
            self._demand[(workspace, key)] = {
                "platform_info": dict(rec.get("platform") or {}),
                "toplevel": str(info["toplevel"]),
                "args": self.baseline_args(info) if entry.get("cls") == "sweep"
                else list(TARGETED_BASELINE_ARGS),
                "by": f"demand:{entry.get('grant_id')}"}

    def request_baseline(self, workspace: str, key: str, *, by: str) -> Optional[dict]:
        """A person's new baseline for a pair the store knows: the document,
        or None when a run is already open. Raises KeyError for an unknown pair."""
        doc = self.baselines.get(workspace, key)
        if doc is None:
            raise KeyError(f"{workspace}/{key}")
        last = doc.get("ready") or doc.get("run") or {}
        return self.baselines.request(workspace, key, platform_info=doc.get("platform_info") or {},
                                      toplevel=doc.get("toplevel") or "",
                                      args=last.get("args") or [], by=by)

    def default_branch(self, top: str, workspace: Optional[str] = None
                       ) -> "tuple[Optional[str], Optional[str]]":
        """The remote's default branch and its tip in the checkout ``top``:
        ``refs/remotes/<remote>/HEAD``, else the first ``pool_push_protected``
        branch the remote has; the remote is the workspace's push remote
        (:meth:`remote_for`). Blocking (git)."""
        cfg = self.config()
        remote = self.remote_for(workspace if workspace is not None else self.workspace_of(top))
        target = _out(top, "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD") or ""
        names = [target.rsplit("/", 1)[-1]] if target.startswith(f"refs/remotes/{remote}/") else []
        names += [b for b in cfg["push_protected"] if b not in names]
        for name in names:
            tip = _out(top, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{name}^{{commit}}")
            if tip:
                return name, tip
        return None, None

    def checkout_of(self, doc: dict) -> Optional[str]:
        """Where a baseline's git calls run: the workspace's registered
        checkout, else the checkout of the request that asked for it. That
        one is often a session's worktree, gone once the session ends."""
        for top in (self.workspace_path(str(doc.get("workspace") or "")), doc.get("toplevel")):
            if top and Path(top).is_dir():
                return str(top)
        return None

    def behind(self, doc: dict) -> Optional[dict]:
        """How far the baseline's commit is behind its branch's tip, as this
        checkout's remote-tracking ref knows it. Blocking (git)."""
        ready = doc.get("ready") or {}
        top, commit, branch = self.checkout_of(doc), ready.get("commit"), ready.get("branch")
        if not (top and commit and branch):
            return None
        remote = self.remote_for(str(doc.get("workspace") or "") or self.workspace_of(str(top)))
        tip = _out(str(top), "rev-parse", "--verify", "-q",
                   f"refs/remotes/{remote}/{branch}^{{commit}}")
        if not tip:
            return None
        count = _out(str(top), "rev-list", "--count", f"{commit}..{tip}")
        finished = _ts(ready.get("finished_at"))
        return {"tip": tip, "commits": int(count) if count and count.isdigit() else None,
                "seconds": None if finished is None else round(self.clock() - finished)}

    def _baseline_job_id(self, workspace: str, key: str, attempt: int) -> str:
        import hashlib

        digest = hashlib.sha256(f"{workspace}/{key}".encode("utf-8")).hexdigest()[:10]
        return f"b-{digest}-{int(self.clock())}.{attempt}"

    async def _baseline_pass(self) -> None:
        for (workspace, key), want in list(self._demand.items()):
            self._demand.pop((workspace, key), None)
            if self.baselines.request(workspace, key, platform_info=want["platform_info"],
                                      toplevel=want["toplevel"], args=want["args"],
                                      by=want["by"]) is not None:
                log.info("pool scheduler: baseline of %s on %s asked for (%s)",
                         workspace, key, want["by"])
        for doc in self.baselines.all():
            run = doc.get("run") or {}
            if run.get("state") != "requested":
                continue
            if float(run.get("retry_after") or 0.0) > self.clock():
                continue  # the last attempt ended without a result: wait out the interval
            workspace, key = doc["workspace"], doc["platform"]
            top = self.checkout_of(doc)
            if top is None:
                self.baselines.fail(workspace, key, (
                    f"no checkout of {workspace} to read its default branch from: neither its "
                    f"registered path nor {doc.get('toplevel') or '?'} exists"))
                continue
            branch, tip = await asyncio.to_thread(self.default_branch, top, workspace)
            if tip is None:
                self.baselines.fail(workspace, key, (
                    f"no default branch of {self.remote_for(workspace)!r} in {top}: "
                    "neither its HEAD nor a pool_push_protected branch"))
                continue
            tree = await asyncio.to_thread(_out, top, "rev-parse", f"{tip}^{{tree}}")
            attempt = int(run.get("attempts") or 0) + 1
            info = doc.get("platform_info") or {}
            job = {"job_id": self._baseline_job_id(workspace, key, attempt), "kind": "sweep",
                   "workspace": workspace, "commit": tip, "tree": tree or "", "ref": branch,
                   "args": list(run.get("args") or []),
                   # ``wsl`` always: a non-WSL key must not go to a WSL worker.
                   "require_platform": {"os": info.get("os") or "", "wsl": bool(info.get("wsl")),
                                        "python": info.get("python") or ""},
                   "origin": {"by": pool_baseline.ORIGIN_BY, "workspace": workspace,
                              "platform": key, "attempt": attempt}}
            try:
                job_id = self.pool.offer(job)
            except ValueError as exc:
                self.baselines.fail(workspace, key, f"the registry refused the job: {exc}")
                continue
            self.baselines.update_run(workspace, key, state="running", job_id=job_id,
                                      attempts=attempt, branch=branch, commit=tip, tree=tree)
            log.info("pool scheduler: baseline of %s on %s offered at %s/%s %s",
                     workspace, key, self.remote_for(workspace), branch, tip[:12])

    def _baseline_of(self, job: dict) -> "tuple[str, str, Optional[dict]]":
        origin = job.get("origin") or {}
        workspace, key = str(origin.get("workspace") or ""), str(origin.get("platform") or "")
        doc = self.baselines.get(workspace, key)
        run = (doc or {}).get("run") or {}
        return workspace, key, run if run.get("job_id") == job.get("job_id") else None

    def _baseline_retry(self, job: dict, reason: str) -> None:
        workspace, key, run = self._baseline_of(job)
        if run is None:
            self.pool.withdraw(job["job_id"])
            return
        # The registry put the ended attempt's job back on its queue: take it
        # off, or a worker claims the attempt that was given up on (and the next
        # attempt's own job is offered beside it).
        self.pool.withdraw(job["job_id"])
        if int(run.get("attempts") or 0) >= self.config()["max_attempts"]:
            self.baselines.fail(workspace, key, f"{reason} ({run.get('attempts')} attempt(s))")
        else:
            self.baselines.update_run(
                workspace, key, state="requested", job_id=None, reason=reason,
                retry_after=self.clock() + self.config().get(
                    "baseline_retry_interval", DEFAULTS["baseline_retry_interval"]))
        log.info("pool scheduler: baseline of %s on %s: %s", workspace, key, reason)

    def _deliver_baseline(self, job: dict) -> None:
        job_id = job["job_id"]
        body = self.pool.result_body(job_id)
        workspace, key, run = self._baseline_of(job)
        if run is None:
            self.pool.ack(job_id)  # superseded: nobody waits for it
            return
        parsed = pool_baseline.parse_junit((body or {}).get("junit"))
        code = (body or {}).get("exit_code")
        worker = (body or {}).get("worker") or "?"
        if body is None or body.get("outcome") not in ("passed", "failed") \
                or code not in pool_baseline.USABLE_EXITS:
            tail = str((body or {}).get("output_tail") or "")[-200:].strip()
            self._baseline_retry(job, f"worker {worker} ended it with outcome "
                                      f"{(body or {}).get('outcome')!r}, exit {code}"
                                      + (f": {tail}" if tail else ""))
        elif parsed is None:
            self._baseline_retry(job, no_junit_reason(worker, body or {}))
        else:
            self.baselines.finish(workspace, key, failures=parsed["failed"], worker=worker)
            log.info("pool scheduler: baseline of %s on %s ready, %d known failure(s)",
                     workspace, key, len(parsed["failed"]))
        self.pool.ack(job_id)

    def _judge(self, job: dict, body: dict, remote: dict) -> None:
        """Take the platform's known failures out of a result (docs 10.6)."""
        if job.get("command") is not None:
            return  # a command's exit stands as it is (claunch-i5bqz.32): no junit, no baseline
        workspace = str(job.get("workspace") or "")
        platform = body.get("platform") or (self.pool.workers.get(
            str(body.get("worker_id") or "")) or {}).get("platform") or {}
        key = worker_pool.platform_key(platform)
        ready = self.baselines.ready(workspace, key)
        # A targeted run is judged like a sweep only when its requester files
        # a receipt that names the exclusions (``origin.judge``, set by
        # ``tools/changed_tests.py``; claunch-i5bqz.9, user decision
        # d-targeted-gate). A hand-run pytest has no such receipt: it ends as
        # the borrowed pytest's own exit (``test_window.replay_remote``) and
        # keeps every failure. The passing record is never updated from a
        # targeted run: a partial selection says nothing about which baseline
        # tests now pass.
        if job.get("kind") == "targeted" and not (job.get("origin") or {}).get("judge"):
            remote.setdefault("pool", {})["baseline"] = {
                "key": f"{workspace}/{key}", "commit": (ready or {}).get("commit"),
                "raw_exit_code": remote.get("exit_code"), "excluded": [], "counted": [],
                "all_failures": [], "skipped": "a targeted run keeps every failure"}
            return
        pool_baseline.judge(remote, body, ready, f"{workspace}/{key}")
        if ready and job.get("kind") != "targeted":
            parsed = pool_baseline.parse_junit(body.get("junit"))
            if body.get("junit_mode") == "failed-only":
                # The worker left the passed testcases out (the report was too big
                # even reduced): nothing here says which known failures now pass.
                log.info("pool scheduler: %s/%s result of job %s carries failed testcases "
                         "only: now_passing not updated", workspace, key, job.get("job_id"))
                self.baselines.note_partial_report(workspace, key, commit=job.get("commit"),
                                                   worker=body.get("worker"))
            elif parsed is not None:
                self.baselines.mark_passing(workspace, key, parsed["passed"],
                                            commit=job.get("commit"),
                                            worker=body.get("worker"))

    # ---- the loop -------------------------------------------------------- #

    def _entries(self) -> Dict[str, dict]:
        return {e["grant_id"]: e for e in self.window.borrowable()}

    async def run_once(self) -> None:
        """One pass: results in, loans kept alive, new loans made, lent
        requests pushed and offered; then the cleanup of refs."""
        if self._busy is None:
            self._busy = asyncio.Lock()
        async with self._busy:
            await self._pass()
        await self.cleanup_once()

    async def cleanup_once(self) -> None:
        """Delete the refs that are done with: the remote refs of ended jobs,
        the local refs of requests that left the queue, and (every
        ``pool_ref_sweep`` seconds) the orphans. Git runs here, so this is no
        part of a pass: a remote that does not answer must not stop the loans'
        beat or the delivery of results (claunch-i5bqz.19)."""
        if self._cleaning is None:
            self._cleaning = asyncio.Lock()
        async with self._cleaning:
            await self._collect()
            # Off the loop: the window's state lock and file read held it on
            # a saturated disk (claunch-lrt95.6).
            entries = await asyncio.to_thread(window_mod.off_loop, self._entries)
            await self._drop_local(entries)
            now = self.clock()
            if now - self._swept_at >= self.config()["ref_sweep"]:
                self._swept_at = now
                await self.sweep_refs()
    async def _pass(self) -> None:
        self.warn_unknown_remote_keys()
        for job in self.pool.pending_results():
            self._deliver(job)
        cfg = self.config()
        now = self.clock()
        entries = self._entries()
        if self.active():
            for entry in entries.values():
                self._note_demand(entry)
            await self._baseline_pass()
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
                self._forget(gid)
                if loan.get("job_id"):
                    self.pool.withdraw(loan["job_id"])
                self._save()
                continue
            if loan["state"] == "offered" and job.get("state") == "queued" \
                    and now - float(loan.get("offered") or now) > cfg["claim_timeout"]:
                gone = self.released_by.setdefault(gid, [])
                for wid in job.get("only_workers") or ():
                    if wid not in gone:
                        gone.append(wid)
                self.give_back(gid, f"no worker took it within {cfg['claim_timeout']:.0f}s")
        # Forget attempts of requests that left the queue.
        stale = [g for g in set(self.attempts) | set(self.released_by) if g not in entries]
        for gid in stale:
            self.attempts.pop(gid, None)
            self.released_by.pop(gid, None)
        if stale:
            self._save()
        if self.active():
            self._note_waiting(entries, now)
            for gid, entry in entries.items():
                if gid in self.loans or entry.get("borrow"):
                    continue
                placed = self.place(entry, False)
                if placed["slot"] in (None, LOCAL):
                    continue
                lent = self.window.borrow(gid, POOL_MACHINE)
                if lent.get("ok"):
                    self.loans[gid] = {"token": lent["token"], "state": "lent", "since": now,
                                       "workspace": self.workspace_of(
                                           str(entry["borrow_info"]["toplevel"])),
                                       "slot": placed["slot"],
                                       "kind": self.kind_of(entry)}
                    self._record(entry, placed)
                    self._save()
        # Push and offer what was lent.
        for gid, loan in list(self.loans.items()):
            if loan["state"] != "lent":
                continue
            entry = self._entries().get(gid)
            if entry is None:
                self._forget(gid)
                self._save()
                continue
            why = self.ineligible(entry)
            if why is not None:
                self.refuse(gid, why)
                continue
            attempt = self.attempts.get(gid, 0) + 1
            try:
                placed = await self._beating(gid, loan, asyncio.to_thread(
                    self.prepare, entry["borrow_info"], f"{gid}.{attempt}"))
            except Refused as exc:
                self.refuse(gid, str(exc))
                continue
            top = str(entry["borrow_info"]["toplevel"])
            if self.loans.get(gid) is not loan:
                # answered or given back while git ran: the push it made is
                # nobody's now
                self._discard(placed["pushed"], top, placed.get("remote"))
                continue
            loan.update(pushed=placed["pushed"], top=top, remote=placed.get("remote"))
            # The window may have revoked the borrow (or the waiter left)
            # while git ran: then the request is no longer the pool's.
            if self.window.borrow_beat(gid, loan["token"], "pool:offering") != "ok":
                self._forget(gid)
                self._save()
                log.info("pool scheduler: %s left the pool before its offer", gid)
                continue
            job = self.job_for(entry, attempt, placed["ref"], loan.get("slot"), placed)
            try:
                job_id = self.pool.offer(job)
            except ValueError as exc:
                self.refuse(gid, f"the registry refused the job: {exc}")
                continue
            loan.update(state="offered", job_id=job_id, kind=job["kind"],
                        offered=self.clock(), ref=placed["ref"], pushed=placed["pushed"],
                        measured=self._measured(entry["borrow_info"]["ref"]))
            self._save()
            self.window.borrow_beat(gid, loan["token"], "pool:offered")

    async def _drop_local(self, entries: Dict[str, dict]) -> None:
        """Delete the local ref of every request that left the window queue."""
        live = {}
        for entry in entries.values():
            ref = (entry.get("borrow_info") or {}).get("ref") or {}
            if ref.get("name"):
                live[str(ref["name"])] = str((entry["borrow_info"]).get("toplevel") or "")
        for name, top in list(self._local.items()):
            if name not in live:
                self._local.pop(name, None)
                await asyncio.to_thread(pool_ref.delete_local, top, name)
        self._local.update({n: t for n, t in live.items() if t})

    async def _beating(self, gid: str, loan: dict, work):
        """Await ``work``, beating the loan's borrow meanwhile."""
        task = asyncio.ensure_future(work)
        while True:
            done, _ = await asyncio.wait({task}, timeout=PREPARE_BEAT)
            if done:
                return task.result()
            if self.loans.get(gid) is loan:
                self.window.borrow_beat(gid, loan["token"], "pool:pushing")

    async def _cleanup_guarded(self) -> None:
        try:
            await self.cleanup_once()
        except Exception:  # noqa: BLE001 -- the next pass starts it again
            log.exception("pool scheduler: ref cleanup failed")

    async def loop(self) -> None:
        self._wake = asyncio.Event()
        if self._busy is None:
            self._busy = asyncio.Lock()
        while True:
            try:
                async with self._busy:
                    await self._pass()
                # Its own task: git on a remote that stalls holds up the
                # cleanup, never the next pass.
                if self._cleanup_task is None or self._cleanup_task.done():
                    self._cleanup_task = asyncio.ensure_future(self._cleanup_guarded())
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
    pool.on_stop = sched.on_stop
    window.pool_router = sched
    app["pool_scheduler"] = sched

    async def start(app_) -> None:
        app_["pool_scheduler_task"] = asyncio.ensure_future(sched.loop())

    async def stop(app_) -> None:
        if sched._cleanup_task is not None:
            sched._cleanup_task.cancel()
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
