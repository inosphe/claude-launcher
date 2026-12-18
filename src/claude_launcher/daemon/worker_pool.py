"""The test worker pool's registry: workers, their tokens, jobs and leases
(claunch-i5bqz.1).

The protocol is ``docs/test-worker-pool.md``; this module is the daemon's half
of it. A test worker (``claunch worker``, a separate process on another
machine or launcher home) asks to register, a person approves it on this
daemon, and from then on the worker beats, long-polls for a lease, reports
progress and posts a result -- every request outbound from the worker, over
the LAN or through a relay's ``PEER_OPEN`` bridge.

* Worker records (``pending`` / ``approved`` / ``rejected`` / ``revoked``) and
  the pending remote config change of each are kept in
  ``<daemon dir>/pool/workers.json``. Tokens and enrolment secrets are stored
  as SHA-256 hashes only; the token's plain text is handed to the worker once.
* Jobs and leases are kept in ``<daemon dir>/pool/leases.json``, so a daemon
  restart does not drop a run a worker is in the middle of: on load every
  active lease's expiry is pushed to ``max(pool_lease_timeout,
  window.REATTACH_GRACE)`` seconds after start. Putting a job on the queue is the
  scheduler's (claunch-i5bqz.4): :meth:`WorkerPool.offer` /
  :meth:`WorkerPool.withdraw`. A lease without a beat or a progress report for
  ``pool_lease_timeout`` seconds is reclaimed by :meth:`WorkerPool.reap` and
  its job goes back on the queue; so is a lease whose worker still beats but
  has reported no phase and no output for ``pool_stall_timeout`` seconds
  (``pool_stall_timeout_testing`` in its testing phase, claunch-i5bqz.23;
  ``pool_stall_timeout_checkout`` in its checkout phase, claunch-efwmg). A
  worker whose checkout fails the same way in more than one slot releases the
  lease with ``checkout_failed``: it ends ``checkout-failed`` with the error's
  first line in ``end_reason`` (claunch-efwmg).

The worker routes sit under ``/pool/`` -- outside ``/api/``, so the daemon's
Bearer middleware does not apply -- and check the worker token themselves,
like ``/peer/*``: the relay does not say who sent a request. The routes a
person uses sit under ``/api/pool/`` behind the usual Bearer/cookie gate, and
a session's approve/reject/revoke/config request is refused the way a borrow
is (``api.h_window_borrow``).

Nothing here touches the borrow runner (``daemon/window_borrow.py``).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import atomic, pool_ref, store
from . import paths, pool_logs

log = logging.getLogger("claunch.daemon.worker_pool")

PROTOCOL = 1
#: The long-poll ceiling: a relay call gives up at 30s (``RelayUplink.peer_http``).
MAX_WAIT = 25.0
#: A result body's ceiling, the borrow's ``RESULT_BODY_MAX``.
RESULT_BODY_MAX = 8 * 1024 * 1024
#: Registration requests waiting for a person at once; more are refused.
MAX_PENDING = 32
#: Finished leases (and finished jobs) kept for the page.
KEEP_FINISHED = 50

#: How often the reaper applies the log limits (pool_log_keep_days,
#: pool_log_total_bytes); each stream's own size limit applies as it is written.
LOG_SWEEP_EVERY = 600.0
#: How long a lease outlives a daemon restart before the reaper may take it:
#: the window's own reattach grace (``daemon/window.py``), so a worker and a
#: window waiter get the same time to come back.
RESTART_GRACE = 300.0

STATUSES = ("pending", "approved", "rejected", "revoked")
JOB_KINDS = ("sweep", "shard", "targeted")
PHASES = ("fetching", "checkout", "setup", "testing", "reporting")
OUTCOMES = ("passed", "failed", "error", "timeout")
#: What a person may do to a running lease (claunch-i5bqz.22, docs 4.5a).
INTERVENTIONS = ("return", "skip", "reject")
OS_NAMES = ("windows", "linux", "macos")

#: Fields a daemon may ask a worker to change (docs/test-worker-pool.md 5.1,
#: claunch-i5bqz.3 CONTRACT). Range checks are the worker's.
REMOTE_FIELDS = ("mode", "min_idle_seconds", "min_free_memory_mb", "min_free_cpu_pct",
                 "min_free_disk_mb", "slot_idle_days",
                 "cpu_count", "cpu_multiplier", "budget", "uv_system_certs",
                 "allow_commands")
BUDGET_FIELDS = ("total", "sweep_width", "targeted_width")
REASON_CODES = ("unknown_field", "out_of_range", "not_remote_editable", "remote_edit_disabled",
                "daemon_not_registered", "bad_request")

#: How a worker reaches this daemon, reported by the worker itself (the relay
#: bridge ends on this daemon's loopback port, so the address says nothing).
TRANSPORTS = ("lan", "relay")

#: Seconds without a phase report or output before a lease is reclaimed, when
#: the settings carry no value (a config dict that predates the keys):
#: the testing phase runs a whole suite, the others a fetch or a setup.
STALL_TIMEOUT = 1800.0
STALL_TIMEOUT_TESTING = 7200.0
#: The same limit in the checkout phase (``pool_stall_timeout_checkout``,
#: claunch-efwmg): the value the other phases had, until the checkout times
#: the lease records (``checkout_seconds``) say otherwise.
STALL_TIMEOUT_CHECKOUT = 1800.0
#: Slots one lease may see fail with the same error before the worker gives
#: it back as ``checkout-failed`` (``pool_checkout_repeat``, claunch-efwmg).
CHECKOUT_REPEAT = 2

#: ``pool_lease_limit`` when the settings carry no value: how long a lease may
#: run from its start, whatever its worker reports (claunch-i5bqz.48).
LEASE_LIMIT = 10800.0

#: The daemon settings the pool page edits (``/api/pool-setting``): setting
#: field -> (``store.DAEMON_DEFAULTS`` key, kind, smallest value, largest value).
#: One table, so a scheduler key (claunch-i5bqz.4) is one more row. A kind is
#: ``bool``, ``number``, ``int`` (a whole number), ``text`` (one word, the
#: bounds are its length), ``list`` (of such words, the bounds are the count),
#: ``order`` (a list of distinct words, claunch-i5bqz.24: ``local`` and worker
#: ids) or ``platform`` (the ``{os?, wsl?, python?}`` of 4.1, no bounds). The scheduler
#: rows' smallest values are the floors ``pool_scheduler.settings`` applies when
#: it reads them, so a saved value is never one the scheduler replaces by its
#: default (tests/test_worker_pool_settings.py holds the two together).
POOL_SETTING_KEYS = {
    "enabled": ("pool_enabled", "bool", None, None),
    "heartbeat": ("pool_heartbeat", "number", 1, 3600),
    "lease_timeout": ("pool_lease_timeout", "number", 1, 86400),
    "lease_limit": ("pool_lease_limit", "number", 60, 604800),
    "worker_timeout": ("pool_worker_timeout", "number", 1, 86400),
    "stall_timeout": ("pool_stall_timeout", "number", 60, 604800),
    "stall_timeout_testing": ("pool_stall_timeout_testing", "number", 60, 604800),
    "stall_timeout_checkout": ("pool_stall_timeout_checkout", "number", 60, 604800),
    "checkout_repeat": ("pool_checkout_repeat", "int", 1, 64),
    "checkout_fail_cooldown": ("pool_checkout_fail_cooldown", "number", 1, 604800),
    "schedule": ("pool_schedule", "bool", None, None),
    "dispatch_order": ("pool_dispatch_order", "order", 0, 50),
    "max_attempts": ("pool_max_attempts", "int", 1, 20),
    "baseline_retry_interval": ("pool_baseline_retry_interval", "number", 1, 86400),
    "claim_timeout": ("pool_claim_timeout", "number", 1, 86400),
    # {workspace name or "*": remote name} (claunch-r1u0c)
    "remotes": ("pool_remotes", "remotes", 1, 255),
    "push_protected": ("pool_push_protected", "list", 0, 50),
    "push_timeout": ("pool_push_timeout", "number", 1, 3600),
    "ref_grace": ("pool_ref_grace", "number", 1, 604800),
    "ref_sweep": ("pool_ref_sweep", "number", 1, 86400),
    "snapshot_untracked": ("pool_snapshot_untracked", "bool", None, None),
    "require_platform": ("pool_require_platform", "platform", None, None),
    # A worker's output kept on the daemon (claunch-i5bqz.26, daemon/pool_logs.py).
    "log_lease_bytes": ("pool_log_lease_bytes", "int", 64 * 1024, 64 * 1024 * 1024),
    "log_phase_bytes": ("pool_log_phase_bytes", "int", 16 * 1024, 16 * 1024 * 1024),
    "log_worker_bytes": ("pool_log_worker_bytes", "int", 16 * 1024, 64 * 1024 * 1024),
    "log_keep_days": ("pool_log_keep_days", "number", 0.04, 365),
    "log_total_bytes": ("pool_log_total_bytes", "int", 1024 * 1024, 64 * 1024 * 1024 * 1024),
}
_NUMERIC_KINDS = ("number", "int")

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class PoolError(Exception):
    """A protocol refusal: the HTTP status and the code of the doc's table 6."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _started_at(value) -> Optional[str]:
    """A worker's ``process_started_at`` as the UTC ISO string the page shows,
    or None for a value that is no ISO time (an old worker sends none)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(value, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out > 0 else default


def settings(doc: Optional[dict] = None) -> dict:
    """The pool's daemon settings (``store.DAEMON_DEFAULTS`` ``pool_*``), read live."""
    cfg = store.daemon_config(doc)
    return {
        "enabled": bool(cfg.get("pool_enabled", True)),
        "heartbeat": _num(cfg.get("pool_heartbeat"), 15.0),
        "lease_timeout": _num(cfg.get("pool_lease_timeout"), 60.0),
        "lease_limit": _num(cfg.get("pool_lease_limit"), LEASE_LIMIT),
        "worker_timeout": _num(cfg.get("pool_worker_timeout"), 60.0),
        "stall_timeout": _num(cfg.get("pool_stall_timeout"), STALL_TIMEOUT),
        "stall_timeout_testing": _num(cfg.get("pool_stall_timeout_testing"), STALL_TIMEOUT_TESTING),
        "stall_timeout_checkout": _num(cfg.get("pool_stall_timeout_checkout"),
                                       STALL_TIMEOUT_CHECKOUT),
        "checkout_repeat": max(1, int(_num(cfg.get("pool_checkout_repeat"), CHECKOUT_REPEAT))),
        **{field: (int if isinstance(default, int) else float)(_num(cfg.get(f"pool_{field}"), float(default)))
           for field, default in pool_logs.DEFAULTS.items()},
    }


def setting_state() -> dict:
    """What ``/api/pool-setting`` answers: each field's saved value and its
    built-in default."""
    cfg = store.daemon_config()
    return {
        "values": {f: cfg.get(key) for f, (key, _k, _lo, _hi) in POOL_SETTING_KEYS.items()},
        "defaults": {f: store.DAEMON_DEFAULTS.get(key) for f, (key, _k, _lo, _hi) in POOL_SETTING_KEYS.items()},
        "limits": {f: [lo, hi] for f, (_key, kind, lo, hi) in POOL_SETTING_KEYS.items()
                   if kind in _NUMERIC_KINDS},
        "kinds": {f: kind for f, (_key, kind, _lo, _hi) in POOL_SETTING_KEYS.items()},
    }


def _check_setting(field: str, kind: str, lo, hi, value) -> None:
    """Refuse a value ``field`` cannot hold; nothing is written by the caller."""
    if kind == "bool":
        if not isinstance(value, bool):
            raise PoolError(400, "bad_request", f"{field} must be true, false or null")
    elif kind in _NUMERIC_KINDS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PoolError(400, "bad_request", f"{field} must be a number or null")
        if kind == "int" and value != int(value):
            raise PoolError(400, "bad_request", f"{field} must be a whole number or null")
        if not lo <= value <= hi:
            raise PoolError(400, "bad_request", f"{field} must be between {lo} and {hi}")
    elif kind == "text":
        if not _word(value, lo, hi):
            raise PoolError(400, "bad_request",
                            f"{field} must be one word of {lo} to {hi} characters or null")
    elif kind == "remotes":
        if not isinstance(value, dict) or len(value) > 200 \
                or not all(_word(k, 1, 64) and _word(v, lo, hi) for k, v in value.items()):
            raise PoolError(400, "bad_request",
                            f"{field} must map workspace names (or '*') to one-word remote "
                            f"names, or be null")
    elif kind == "list":
        if not isinstance(value, list) or not lo <= len(value) <= hi \
                or not all(_word(v, 1, 255) for v in value):
            raise PoolError(400, "bad_request",
                            f"{field} must be a list of up to {hi} words or null")
    elif kind == "order":
        if not isinstance(value, list) or not lo <= len(value) <= hi \
                or not all(_word(v, 1, 64) for v in value):
            raise PoolError(400, "bad_request",
                            f"{field} must be a list of up to {hi} words (local or a worker id) or null")
        if len(set(value)) != len(value):
            raise PoolError(400, "bad_request", f"{field} names a slot twice")
    else:
        _check_platform(field, value)


def _word(value, lo: int, hi: int) -> bool:
    return isinstance(value, str) and lo <= len(value) <= hi and not any(c.isspace() for c in value)


def _check_platform(field: str, value) -> None:
    if not isinstance(value, dict) or set(value) - {"os", "wsl", "python"}:
        raise PoolError(400, "bad_request", f"{field} must be an object of os, wsl and python, or null")
    if "os" in value and value["os"] not in OS_NAMES:
        raise PoolError(400, "bad_request", f"{field}.os must be one of {', '.join(OS_NAMES)}")
    if "wsl" in value and not isinstance(value["wsl"], bool):
        raise PoolError(400, "bad_request", f"{field}.wsl must be true or false")
    if "python" in value and not (isinstance(value["python"], str)
                                  and re.fullmatch(r"\d+\.\d+", value["python"])):
        raise PoolError(400, "bad_request", f"{field}.python must be like 3.12")


def set_settings(body: dict) -> dict:
    """Write the fields in ``body`` (``null`` restores a default); a refusal
    writes nothing."""
    writes = {}
    for field, (key, kind, lo, hi) in POOL_SETTING_KEYS.items():
        if field not in body:
            continue
        value = body[field]
        if value is None:
            pass  # set_daemon_field(None) drops the key: the default applies
        else:
            _check_setting(field, kind, lo, hi, value)
            if kind == "int":
                value = int(value)  # 3.0 passes as a whole number; keep it as 3
        writes[key] = value
    if not writes:
        raise PoolError(400, "bad_request", f"give one of {', '.join(POOL_SETTING_KEYS)}")
    for key, value in writes.items():
        store.set_daemon_field(key, value)
    return setting_state()


def pool_path() -> Path:
    return paths.daemon_dir() / "pool" / "workers.json"


def leases_path(workers: Path) -> Path:
    return workers.with_name("leases.json")


def logs_dir(workers: Path) -> Path:
    """Where lease output and worker logs live (daemon/pool_logs.py): kept
    out of leases.json for the reason results are."""
    return workers.with_name("logs")


def results_dir(workers: Path) -> Path:
    """Where result bodies live, one file per job: kept out of leases.json,
    which is rewritten on every grant, progress report and reap."""
    return workers.with_name("results")


#: The result fields that stay on the job (and in leases.json); the rest
#: (output_tail, junit) is the body, in :func:`results_dir`.
SUMMARY_FIELDS = ("outcome", "exit_code", "platform", "commit", "tree", "duration",
                  "counts", "origin", "worker_id", "worker", "submitted_at")


#: Characters of a lease's command kept from a heartbeat (the worker cuts at 200).
ACTIVITY_COMMAND_MAX = 200


def _number(value, low: float, high: float) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if low <= value <= high else None


def _activity(value) -> Optional[dict]:
    """The ``activity`` a worker says of a running lease (claunch-i5bqz.26.1):
    the fields that have the expected shape, the rest dropped. Never raises:
    a bad activity must not fail the heartbeat that extends the lease."""
    if not isinstance(value, dict):
        return None
    out: Dict[str, Any] = {}
    age = _number(value.get("phase_age"), 0, 10 ** 7)
    if age is not None:
        out["phase_age"] = round(age, 1)
    command = value.get("command")
    if isinstance(command, str) and command:
        out["command"] = command[:ACTIVITY_COMMAND_MAX]
    pid = value.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid < 2 ** 32:
        out["pid"] = pid
    pytest = value.get("pytest")
    if isinstance(pytest, dict):
        progress = {}
        percent = _number(pytest.get("percent"), 0, 100)
        if percent is not None:
            progress["percent"] = int(percent)
        total = pytest.get("total")
        if isinstance(total, int) and not isinstance(total, bool) and 0 <= total < 10 ** 7:
            progress["total"] = total
        if progress:
            out["pytest"] = progress
    return out


def _disk(value: dict) -> dict:
    """A heartbeat's ``disk`` (claunch-f4ucp) with its numbers checked: a
    value that is not a finite number becomes None."""
    def num(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v \
                or v in (float("inf"), float("-inf")):
            return None
        return v
    path = value.get("path")
    return {"free_mb": num(value.get("free_mb")), "min_free_mb": num(value.get("min_free_mb")),
            "path": str(path)[:260] if path else None, "low": value.get("low") is True}


def _str_list(value) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(v) for v in value if isinstance(v, (str, int)) and str(v)]


def _platform(value) -> dict:
    if not isinstance(value, dict):
        raise PoolError(400, "bad_request", "platform must be an object")
    os_name = str(value.get("os") or "")
    if os_name not in OS_NAMES:
        raise PoolError(400, "bad_request", f"platform.os must be one of {', '.join(OS_NAMES)}")
    python = str(value.get("python") or "")
    if not re.match(r"^\d+\.\d+(\.\d+)?", python):
        raise PoolError(400, "bad_request", "platform.python must be a version like 3.12.4")
    out = {"os": os_name, "arch": str(value.get("arch") or ""), "python": python}
    if value.get("release"):
        out["release"] = str(value["release"])
    if value.get("wsl"):
        out["wsl"] = True
    return out


def _minor(version: str) -> str:
    return ".".join(str(version or "").split(".")[:2])


def platform_key(platform: dict) -> str:
    """``<os>[-wsl]-py<major.minor>``: the key the per-platform baseline
    (claunch-i5bqz.5) groups known failures by."""
    platform = platform or {}
    wsl = "-wsl" if platform.get("wsl") else ""
    return f"{platform.get('os') or 'unknown'}{wsl}-py{_minor(platform.get('python') or '')}"


def commands_allowed(rec: dict, workspace: str) -> bool:
    """Whether ``rec``'s operator lets it run a request that is not pytest
    for ``workspace`` (claunch-i5bqz.32, .38), as its heartbeat reported it:

    * ``config.allow_commands`` (a bool, default true on the worker): that
      value, for the workspaces the worker allows at all;
    * else ``config.command_workspaces`` (a list, what a worker older than
      ``allow_commands`` sends): only the workspaces it lists. That worker
      refuses a command outside its list itself, so a job outside it is not
      handed to it;
    * else (no config, or neither key): no. A worker that reports neither
      predates commands altogether and cannot run one.
    """
    if workspace not in (rec.get("workspaces") or []):
        return False
    config = rec.get("config") or {}
    allow = config.get("allow_commands")
    if isinstance(allow, bool):
        return allow
    return workspace in _str_list(config.get("command_workspaces"))


def platform_matches(platform: dict, required: Optional[dict]) -> bool:
    """Whether a worker on ``platform`` may take a job asking for ``required``."""
    if not required:
        return True
    platform = platform or {}
    if required.get("os") and required["os"] != platform.get("os"):
        return False
    if "wsl" in required and bool(required["wsl"]) != bool(platform.get("wsl")):
        return False
    if required.get("python") and _minor(required["python"]) != _minor(platform.get("python") or ""):
        return False
    return True


def _safe_file(path: str) -> bool:
    p = str(path).replace("\\", "/")
    return bool(p) and not p.startswith("/") and not re.match(r"^[A-Za-z]:", p) \
        and ".." not in p.split("/")


def check_protocol(body: dict) -> None:
    if body.get("protocol") != PROTOCOL:
        raise PoolError(400, "protocol_unsupported",
                        f"protocol {body.get('protocol')!r} is not supported (this daemon speaks {PROTOCOL})")


def check_remote_set(change: object) -> dict:
    """The ``set`` of a person's remote config change, keys checked against
    :data:`REMOTE_FIELDS` (values are the worker's to range-check)."""
    if not isinstance(change, dict) or not change:
        raise PoolError(400, "bad_request", "set must be a non-empty object")
    bad = [k for k in change if k not in REMOTE_FIELDS]
    if bad:
        raise PoolError(400, "not_remote_editable",
                        f"cannot be changed remotely: {', '.join(sorted(map(str, bad)))}")
    if "budget" in change:
        budget = change["budget"]
        if not isinstance(budget, dict) or not budget:
            raise PoolError(400, "bad_request", "budget must be a non-empty object")
        bad = [k for k in budget if k not in BUDGET_FIELDS]
        if bad:
            raise PoolError(400, "not_remote_editable",
                            f"cannot be changed remotely: budget.{', budget.'.join(sorted(bad))}")
    return dict(change)


class WorkerPool:
    """The registry. One per daemon (``app["worker_pool"]``).

    ``clock`` is injectable for tests; ``daemon_name`` names this daemon in a
    config change it sends (``config_change.daemon``); ``on_done`` /
    ``on_requeue`` are the scheduler's hooks (claunch-i5bqz.4), called with the
    job dict.
    """

    def __init__(self, path: Optional[Path] = None, *,
                 clock: Callable[[], float] = time.time,
                 daemon_name: Callable[[], str] = lambda: "",
                 config: Optional[Callable[[], dict]] = None,
                 on_done: Optional[Callable[[dict], None]] = None,
                 on_requeue: Optional[Callable[[dict], None]] = None,
                 on_stop: Optional[Callable[[dict, str, str], None]] = None) -> None:
        self.path = Path(path) if path is not None else pool_path()
        self.clock = clock
        self.daemon_name = daemon_name
        # Looked up at call time so the daemon's settings are read live.
        self.config = config or (lambda: settings())
        self.on_done = on_done
        self.on_requeue = on_requeue
        # A person's skip/reject (claunch-i5bqz.22): (job, action, reason).
        self.on_stop = on_stop
        self.workers: Dict[str, dict] = {}
        self.jobs: Dict[str, dict] = {}
        self.leases: Dict[str, dict] = {}
        self._queue: List[str] = []
        self._cond: Optional[asyncio.Condition] = None
        # Each lease's output and each worker's own log (claunch-i5bqz.26).
        self.logs = pool_logs.LogStore(logs_dir(self.path), limits=lambda: self.config(),
                                       clock=self.clock)
        self._load()
        self._load_leases()

    # ---- persistence ---------------------------------------------------- #

    def _load(self) -> None:
        try:
            doc = json.loads(atomic.read_text(self.path))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("worker pool: unreadable %s, starting empty", self.path, exc_info=True)
            return
        workers = doc.get("workers") if isinstance(doc, dict) else None
        if isinstance(workers, dict):
            self.workers = {k: v for k, v in workers.items() if isinstance(v, dict)}

    def _load_leases(self) -> None:
        path = leases_path(self.path)
        try:
            doc = json.loads(atomic.read_text(path))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("worker pool: unreadable %s, no jobs kept", path, exc_info=True)
            return
        if not isinstance(doc, dict):
            return
        self.jobs = {k: v for k, v in (doc.get("jobs") or {}).items() if isinstance(v, dict)}
        self.leases = {k: v for k, v in (doc.get("leases") or {}).items() if isinstance(v, dict)}
        self._queue = [j for j in doc.get("queue") or [] if j in self.jobs
                       and self.jobs[j].get("state") == "queued"]
        now = self.clock()
        floor = now + max(self.config()["lease_timeout"], RESTART_GRACE)
        for lease in self.leases.values():
            if lease.get("state") == "active":
                lease["expires"] = max(float(lease.get("expires") or 0), floor)
                # The stored progress time is from before the daemon went down:
                # judging a stall by it could reclaim the lease before its
                # worker has had a beat to refresh it (claunch-i5bqz.27).
                lease["restarted_at"] = now

    def _save_leases(self) -> None:
        path = leases_path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"version": 1, "queue": self._queue, "jobs": self.jobs,
                           "leases": self.leases}, ensure_ascii=False)
        with atomic.scratch(path) as tmp:
            tmp.write_text(data, encoding="utf-8")
            atomic.replace(tmp, path)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"version": 1, "workers": self.workers}, ensure_ascii=False, indent=1)
        with atomic.scratch(self.path) as tmp:
            tmp.write_text(data, encoding="utf-8")
            atomic.replace(tmp, self.path)

    # ---- views ---------------------------------------------------------- #

    def liveness(self, rec: dict) -> str:
        beat = rec.get("last_heartbeat")
        if beat is None:
            return "never"
        if rec.get("status") == "approved" and self.clock() - beat <= self.config()["worker_timeout"]:
            return "online"
        return "offline"

    def public(self, rec: dict) -> dict:
        out = {k: v for k, v in rec.items() if k not in ("token_hash", "secret_hash", "token_plain")}
        out["liveness"] = self.liveness(rec)
        out["platform_key"] = platform_key(rec.get("platform") or {})
        out["last_heartbeat_at"] = _iso(rec.get("last_heartbeat"))
        out["leases"] = [lid for lid, lease in self.leases.items()
                         if lease["worker_id"] == rec["worker_id"] and lease["state"] == "active"]
        # What the budget is spent on right now: active leases, by job kind.
        use = {"total": len(out["leases"]), "sweep": 0, "targeted": 0}
        for lid in out["leases"]:
            kind = (self.jobs.get(self.leases[lid]["job_id"]) or {}).get("kind")
            if kind in ("sweep", "shard"):
                use["sweep"] += 1
            elif kind == "targeted":
                use["targeted"] += 1
        out["budget_use"] = use
        return out

    def list_workers(self) -> List[dict]:
        return [self.public(r) for r in sorted(self.workers.values(),
                                               key=lambda r: r.get("created", 0))]

    def list_leases(self) -> dict:
        return {
            "jobs": [dict(self.jobs[j]) for j in self._queue if j in self.jobs],
            "leases": [self._lease_view(lease) for lease in self.leases.values()],
        }

    def _lease_view(self, lease: dict) -> dict:
        out = {k: v for k, v in lease.items() if k != "result"}
        out["expires_at"] = _iso(lease.get("expires"))
        out["issued_at"] = _iso(lease.get("issued"))
        out["last_progress_at"] = _iso(lease.get("last_progress"))
        out["last_output_at"] = _iso(lease.get("last_output_at"))
        # ``activity.phase_age`` is as of ``activity_at`` (the heartbeat).
        out["activity_at"] = _iso(lease.get("activity_at"))
        out["stall_limit"] = self.stall_limit(lease)
        out["log_bytes"] = self.logs.lease_bytes(lease["lease_id"])
        # The lease list keeps the four fields 4.1 names (a worker's page and
        # the harness read it); the stop routes answer with _job_view below.
        job = self.jobs.get(lease.get("job_id")) or {}
        out["job"] = {"kind": job.get("kind"), "workspace": job.get("workspace"),
                      "commit": job.get("commit"), "origin": job.get("origin") or {}}
        return out

    @staticmethod
    def _job_view(job: dict) -> dict:
        return {"job_id": job.get("job_id"), "state": job.get("state"),
                "kind": job.get("kind"), "workspace": job.get("workspace"),
                "commit": job.get("commit"), "origin": job.get("origin") or {},
                "ref": job.get("ref"), "audit": job.get("audit")}

    # ---- registration --------------------------------------------------- #

    def _worker(self, worker_id: str) -> dict:
        rec = self.workers.get(str(worker_id or ""))
        if rec is None:
            raise PoolError(404, "unknown_worker", f"no worker {worker_id!r}")
        return rec

    def register(self, body: dict) -> dict:
        check_protocol(body)
        name = str(body.get("name") or "")
        if not _NAME_RE.match(name):
            raise PoolError(400, "bad_request", "name must be 1-64 of [A-Za-z0-9._-]")
        secret = body.get("enroll_secret")
        if not isinstance(secret, str) or len(secret) < 32:
            raise PoolError(400, "bad_request", "enroll_secret must be a string of 32+ characters")
        platform = _platform(body.get("platform"))
        pending = sum(1 for r in self.workers.values() if r.get("status") == "pending")
        if pending >= MAX_PENDING:
            raise PoolError(429, "too_many_pending",
                            f"{pending} registrations already wait for a person")
        worker_id = "w-" + secrets.token_hex(4)
        while worker_id in self.workers:
            worker_id = "w-" + secrets.token_hex(4)
        now = self.clock()
        self.workers[worker_id] = {
            "worker_id": worker_id,
            "name": name,
            "status": "pending",
            "platform": platform,
            "version": str(body.get("version") or ""),
            "transport": body.get("transport") if body.get("transport") in TRANSPORTS else None,
            "process_started_at": _started_at(body.get("process_started_at")),
            "workspaces": _str_list(body.get("workspaces")),
            "budget": body.get("budget") if isinstance(body.get("budget"), dict) else {},
            "policy_state": None,
            "config": None,
            "last_change": None,
            "remote_edit": None,
            "config_change": None,
            "created": now,
            "created_at": _iso(now),
            "decided_at": None,
            "last_heartbeat": None,
            "secret_hash": _hash(secret),
            "token_hash": None,
            "token_delivered": False,
        }
        self._save()
        return {"worker_id": worker_id, "status": "pending"}

    def register_status(self, body: dict) -> dict:
        check_protocol(body)
        rec = self._worker(body.get("worker_id"))
        secret = body.get("enroll_secret")
        if not isinstance(secret, str) or not hmac.compare_digest(_hash(secret), rec["secret_hash"]):
            raise PoolError(401, "token_mismatch", "enroll_secret does not match")
        out = {"worker_id": rec["worker_id"], "status": rec["status"]}
        plain = rec.get("token_plain")
        if rec["status"] == "approved" and plain:
            # Handed out again on every ask until the token is first used
            # (authenticate drops it): a lost answer must not cost a second
            # approval.
            out["token"] = plain
            rec["token_delivered"] = True
            self._save()
        return out

    def _decide(self, worker_id: str, frm: Tuple[str, ...], to: str) -> dict:
        rec = self._worker(worker_id)
        if rec["status"] not in frm:
            raise PoolError(409, "not_approved",
                            f"worker {worker_id} is {rec['status']}, cannot become {to}")
        rec["status"] = to
        rec["decided_at"] = _iso(self.clock())
        return rec

    def approve(self, worker_id: str) -> dict:
        rec = self._decide(worker_id, ("pending",), "approved")
        token = secrets.token_urlsafe(32)
        rec["token_hash"] = _hash(token)
        # Held until the worker first authenticates with it (authenticate).
        # It is on disk in the meantime so a restart between approval and
        # collection does not strand the worker.
        rec["token_plain"] = token
        rec["token_delivered"] = False
        self._save()
        return self.public(rec)

    def reject(self, worker_id: str) -> dict:
        rec = self._decide(worker_id, ("pending",), "rejected")
        self._save()
        return self.public(rec)

    def revoke(self, worker_id: str) -> dict:
        rec = self._decide(worker_id, ("approved",), "revoked")
        rec.pop("token_plain", None)
        if rec.get("config_change"):
            rec["config_change"]["status"] = "superseded"
            rec["config_change"] = None
        self._save()
        for lease in list(self.leases.values()):
            if lease["worker_id"] == worker_id and lease["state"] == "active":
                self._end_lease(lease, "revoked", requeue=True)
        return self.public(rec)

    def remove(self, worker_id: str) -> dict:
        """A person drops a worker record from the registry (docs 2.1/2.4).
        An approved worker that is online must be revoked and stopped first;
        a worker holding an active lease is refused."""
        rec = self._worker(worker_id)
        if rec.get("status") == "approved" and self.liveness(rec) == "online":
            raise PoolError(409, "worker_online",
                            f"worker {worker_id} is online; revoke it and stop the worker first")
        active = [lid for lid, lease in self.leases.items()
                  if lease["worker_id"] == worker_id and lease["state"] == "active"]
        if active:
            raise PoolError(409, "worker_busy",
                            f"worker {worker_id} has active lease(s): {', '.join(sorted(active))}")
        self.workers.pop(worker_id, None)
        self._save()
        return {"worker_id": worker_id, "removed": True}

    def remove_lease(self, lease_id: str) -> dict:
        """A person drops an ended lease record from the list. An active lease
        is refused: return, skip or reject it first (docs 4.5a)."""
        lid = str(lease_id or "")
        lease = self.leases.get(lid)
        if lease is None:
            raise PoolError(404, "unknown_lease", f"no lease {lease_id!r}")
        if lease["state"] == "active":
            raise PoolError(409, "lease_active",
                            f"lease {lid} is active; return, skip or reject it first")
        self.leases.pop(lid, None)
        self._save_leases()
        return {"lease_id": lid, "removed": True}

    def authenticate(self, authorization: Optional[str]) -> dict:
        """The approved worker behind an ``Authorization: Bearer`` header."""
        auth = str(authorization or "")
        if not auth.startswith("Bearer ") or not auth[7:].strip():
            raise PoolError(401, "token_required", "Authorization: Bearer <worker token> is required")
        digest = _hash(auth[7:].strip())
        for rec in self.workers.values():
            stored = rec.get("token_hash")
            if stored and hmac.compare_digest(stored, digest):
                if rec["status"] != "approved":
                    raise PoolError(403, "not_approved", f"worker {rec['worker_id']} is {rec['status']}")
                if rec.get("token_plain"):
                    rec.pop("token_plain", None)
                    rec["token_used_at"] = _iso(self.clock())
                    self._save()
                return rec
        raise PoolError(401, "token_mismatch", "the worker token matches no approved worker")

    # ---- heartbeat ------------------------------------------------------ #

    def heartbeat(self, rec: dict, body: dict) -> dict:
        check_protocol(body)
        now = self.clock()
        rec["last_heartbeat"] = now
        if body.get("version"):
            rec["version"] = str(body["version"])
        if body.get("platform") is not None:
            rec["platform"] = _platform(body["platform"])
        if isinstance(body.get("workspaces"), list):
            rec["workspaces"] = _str_list(body["workspaces"])
        for key in ("budget", "policy_state", "config", "last_change"):
            if isinstance(body.get(key), dict):
                rec[key] = body[key]
        # Free disk on the worker's slots volume and its min_free_disk_mb
        # (claunch-f4ucp): {free_mb, min_free_mb, path, low}. A worker from
        # before the field sends none and the record keeps no value.
        if isinstance(body.get("disk"), dict):
            rec["disk"] = _disk(body["disk"])
        if isinstance(body.get("remote_edit"), bool):
            rec["remote_edit"] = body["remote_edit"]
        if body.get("transport") in TRANSPORTS:
            rec["transport"] = body["transport"]
        # The worker process's own start time (claunch-i5bqz.29): a restart is
        # the one thing that changes it. A body without it (an old worker)
        # leaves the record as it was.
        started = _started_at(body.get("process_started_at"))
        if started is not None:
            rec["process_started_at"] = started
        cancel = []
        reported = body.get("leases") if isinstance(body.get("leases"), list) else []
        for item in reported:
            lid = str(item.get("lease_id") or "") if isinstance(item, dict) else ""
            lease = self.leases.get(lid)
            if lease is None or lease["worker_id"] != rec["worker_id"] or lease["state"] != "active":
                cancel.append(lid)
                continue
            lease["expires"] = now + self.config()["lease_timeout"]
            # ``last_progress`` is the phase report only, not this heartbeat:
            # the worker names every running lease on every heartbeat, so
            # refreshing it here would show a stalled lease as freshly
            # progressing (review 2 on claunch-i5bqz.22).
            if item.get("phase") in PHASES:
                lease["phase"] = item["phase"]
            # What the worker says of the phase's inside (claunch-i5bqz.23,
            # agreed with .26): seconds since its last output on ITS monotonic
            # clock, so a worker's clock offset never moves the stall judgment.
            # A worker that does not send them (an older one) leaves both unset.
            idle = item.get("output_idle")
            if isinstance(idle, (int, float)) and not isinstance(idle, bool) and idle >= 0:
                lease["last_output_at"] = now - float(idle)
            if isinstance(item.get("proc_alive"), bool):
                lease["proc_alive"] = item["proc_alive"]
            # A worker that sends no activity (an older one) leaves it unset.
            activity = _activity(item.get("activity"))
            if activity is not None:
                lease["activity"] = activity
                lease["activity_at"] = now
        self._save()
        out = {"interval": self.config()["heartbeat"], "status": rec["status"], "cancel": cancel}
        change = rec.get("config_change")
        if change and change.get("status") == "pending":
            out["config_change"] = {"change_id": change["change_id"], "daemon": change["daemon"],
                                    "set": change["set"]}
        return out

    # ---- remote config -------------------------------------------------- #

    def request_config(self, worker_id: str, body: dict) -> dict:
        rec = self._worker(worker_id)
        change = check_remote_set(body.get("set"))
        if rec["status"] != "approved":
            raise PoolError(409, "not_approved", f"worker {worker_id} is {rec['status']}")
        if rec.get("remote_edit") is False:
            raise PoolError(409, "remote_edit_disabled",
                            f"worker {worker_id} does not allow this daemon to edit its settings")
        old = rec.get("config_change")
        if old and old.get("status") == "pending":
            old["status"] = "superseded"
        now = self.clock()
        rec["config_change"] = {
            "change_id": "c-" + secrets.token_hex(4),
            "daemon": self.daemon_name() or "",
            "set": change,
            "status": "pending",
            "requested_at": _iso(now),
            "answered_at": None,
            "reasons": [],
        }
        self._save()
        return {"change_id": rec["config_change"]["change_id"], "status": "pending"}

    def config_result(self, rec: dict, body: dict) -> dict:
        check_protocol(body)
        change = rec.get("config_change")
        cid = str(body.get("change_id") or "")
        if not change or change.get("change_id") != cid:
            raise PoolError(404, "unknown_change", f"no pending change {cid!r} for this worker")
        applied = body.get("applied")
        if not isinstance(applied, bool):
            raise PoolError(400, "bad_request", "applied must be true or false")
        reasons = body.get("reasons") if isinstance(body.get("reasons"), list) else []
        change["status"] = "applied" if applied else "rejected"
        change["reasons"] = [r for r in reasons if isinstance(r, dict)]
        change["answered_at"] = _iso(self.clock())
        if isinstance(body.get("config"), dict):
            rec["config"] = body["config"]
        if isinstance(body.get("last_change"), dict):
            rec["last_change"] = body["last_change"]
        rec["config_change_last"] = change
        rec["config_change"] = None
        self._save()
        return {"recorded": True}

    # ---- jobs and leases ------------------------------------------------ #

    def _condition(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    def _notify(self) -> None:
        cond = self._cond
        if cond is None:
            return

        async def wake() -> None:
            async with cond:
                cond.notify_all()

        try:
            asyncio.get_running_loop().create_task(wake())
        except RuntimeError:
            pass  # no loop: nobody can be waiting

    def offer(self, job: dict) -> str:
        """Put a job on the queue (the scheduler's call); its ``job_id``."""
        kind = job.get("kind")
        if kind not in JOB_KINDS:
            raise ValueError(f"job kind must be one of {JOB_KINDS}")
        for key in ("workspace", "commit", "tree"):
            if not job.get(key):
                raise ValueError(f"job wants {key}")
        args = [str(a) for a in job.get("args") or []]
        if any(a.startswith("@") for a in args):
            raise ValueError("job args may not read arguments from a file (@file); use files")
        files = job.get("files")
        if files is not None:
            if not isinstance(files, list) or not all(isinstance(f, str) and _safe_file(f) for f in files):
                raise ValueError("job files must be repository-relative paths")
        command = job.get("command")
        # The first word names the program; later words are arguments and may
        # be empty, as the worker's check_command accepts (claunch-i5bqz.37).
        if command is not None and (not isinstance(command, list) or not command
                                    or not isinstance(command[0], str) or not command[0]
                                    or not all(isinstance(w, str) for w in command)):
            raise ValueError("job command must be a non-empty list of strings")
        required = job.get("require_platform")
        if required is not None and not isinstance(required, dict):
            raise ValueError("require_platform must be an object")
        exclude = job.get("exclude_workers")
        if exclude is not None and (not isinstance(exclude, list)
                                    or not all(isinstance(w, str) for w in exclude)):
            raise ValueError("exclude_workers must be a list of worker ids")
        only = job.get("only_workers")
        if only is not None and (not isinstance(only, list) or not all(isinstance(w, str) for w in only)):
            raise ValueError("only_workers must be a list of worker ids")
        job_id = str(job.get("job_id") or "j-" + secrets.token_hex(5))
        # The id names the result file (results/<job_id>.json), so it may not
        # carry a path separator out of that directory.
        if not _NAME_RE.match(job_id):
            raise ValueError("job_id must match [A-Za-z0-9._-]{1,64}")
        if job_id in self.jobs and self.jobs[job_id]["state"] in ("queued", "leased"):
            return job_id
        rec = {
            "job_id": job_id, "kind": kind, "workspace": str(job["workspace"]),
            "commit": str(job["commit"]), "tree": str(job["tree"]),
            "ref": job.get("ref"), "args": args,
            "files": list(files) if files is not None else None,
            "shard": job.get("shard"), "timeout": job.get("timeout"),
            "require_platform": dict(required) if required else None,
            "exclude_workers": list(exclude) if exclude else None,
            "only_workers": list(only) if only else None,
            "origin": job.get("origin") if isinstance(job.get("origin"), dict) else {},
            "state": "queued", "offered_at": _iso(self.clock()), "result": None,
        }
        if command is not None:
            # A command that is not pytest (claunch-i5bqz.32): kept only when
            # set, so a pytest job's record keeps its shape; _match hands it
            # only to a worker that allows commands for the workspace.
            rec["command"] = list(command)
        push = job.get("push")
        if isinstance(push, dict) and push.get("url"):
            # Where the job's ref was pushed (claunch-r1u0c), userinfo off:
            # the worker compares it with the remote it fetches from.
            rec["push"] = {"remote": str(push.get("remote") or ""),
                           "url": pool_ref.public_url(str(push["url"]))}
        self.jobs[job_id] = rec
        self._queue.append(job_id)
        self._save_leases()
        self._notify()
        return job_id

    def withdraw(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None or job["state"] in ("done", "withdrawn"):
            return False
        if job_id in self._queue:
            self._queue.remove(job_id)
        # A copy: _end_lease trims ended leases out of self.leases once more
        # than KEEP_FINISHED are kept, which broke this loop with "dictionary
        # changed size during iteration" on every scheduler pass that
        # withdrew a job (2026-12-11).
        for lease in list(self.leases.values()):
            if lease["job_id"] == job_id and lease["state"] == "active":
                self._end_lease(lease, "cancelled", requeue=False)
        job["state"] = "withdrawn"
        self._save_leases()
        return True

    def _match(self, rec: dict, kinds: List[str], workspaces: List[str]) -> Optional[str]:
        for job_id in self._queue:
            job = self.jobs[job_id]
            if rec["worker_id"] in (job.get("exclude_workers") or ()):
                continue  # it released this job (claunch-i5bqz.8)
            if job.get("command") is not None \
                    and not commands_allowed(rec, job["workspace"]):
                # A command that is not pytest (claunch-i5bqz.32) goes only to
                # a worker whose operator allowed commands for the workspace;
                # checked here, at the hand-over, so a worker that registered
                # after the job was made is held to it too.
                continue
            if job.get("only_workers") and rec["worker_id"] not in job["only_workers"]:
                continue  # the scheduler placed it on another slot (claunch-i5bqz.24)
            if job["kind"] in kinds and job["workspace"] in workspaces \
                    and platform_matches(rec.get("platform") or {}, job.get("require_platform")):
                return job_id
        return None

    def _grant(self, rec: dict, job_id: str) -> dict:
        self._queue.remove(job_id)
        job = self.jobs[job_id]
        job["state"] = "leased"
        now = self.clock()
        lease_id = "l-" + secrets.token_hex(5)
        lease = {
            "lease_id": lease_id, "job_id": job_id, "worker_id": rec["worker_id"],
            "state": "active", "phase": None, "detail": None,
            "issued": now, "expires": now + self.config()["lease_timeout"], "ended_at": None,
        }
        self.leases[lease_id] = lease
        self._save_leases()
        public_job = {k: v for k, v in job.items()
                      if k not in ("state", "result", "offered_at", "exclude_workers",
                                   "only_workers")}
        # The limit as set now, for the run's whole length (claunch-i5bqz.48).
        public_job["lease_limit"] = float(self.config().get("lease_limit") or LEASE_LIMIT)
        # Slots that may fail the same way before the worker stops (claunch-efwmg).
        public_job["checkout_repeat"] = int(self.config().get("checkout_repeat") or CHECKOUT_REPEAT)
        return {"lease_id": lease_id, "job": public_job,
                "issued_at": _iso(lease["issued"]), "expires_at": _iso(lease["expires"])}

    async def claim(self, rec: dict, body: dict) -> Optional[dict]:
        """Long-poll for a lease: the lease, or None when ``wait`` ran out."""
        check_protocol(body)
        try:
            wait = min(max(float(body.get("wait", MAX_WAIT)), 0.0), MAX_WAIT)
        except (TypeError, ValueError):
            raise PoolError(400, "bad_request", "wait must be a number") from None
        kinds = [k for k in _str_list(body.get("kinds")) if k in JOB_KINDS] \
            if body.get("kinds") is not None else list(JOB_KINDS)
        allowed = rec.get("workspaces") or []
        workspaces = [w for w in _str_list(body.get("workspaces")) if w in allowed] \
            if body.get("workspaces") is not None else list(allowed)
        cond = self._condition()
        deadline = time.monotonic() + wait
        async with cond:
            while True:
                if rec["status"] != "approved":
                    raise PoolError(403, "not_approved", f"worker {rec['worker_id']} is {rec['status']}")
                job_id = self._match(rec, kinds, workspaces)
                if job_id is not None:
                    return self._grant(rec, job_id)
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                try:
                    await asyncio.wait_for(cond.wait(), timeout=left)
                except asyncio.TimeoutError:
                    pass

    def _lease(self, rec: dict, lease_id: str) -> dict:
        lease = self.leases.get(str(lease_id or ""))
        if lease is None:
            raise PoolError(404, "unknown_lease", f"no lease {lease_id!r}")
        if lease["worker_id"] != rec["worker_id"]:
            raise PoolError(409, "lease_not_yours", f"lease {lease_id} belongs to another worker")
        if lease["state"] != "active":
            raise PoolError(410, "lease_gone", f"lease {lease_id} is {lease['state']}")
        return lease

    def progress(self, rec: dict, lease_id: str, body: dict) -> dict:
        check_protocol(body)
        lease = self._lease(rec, lease_id)
        phase = body.get("phase")
        if phase not in PHASES:
            raise PoolError(400, "bad_request", f"phase must be one of {', '.join(PHASES)}")
        self._time_checkout(lease, phase)
        lease["phase"] = phase
        lease["detail"] = str(body.get("detail") or "")[:200] or None
        lease["expires"] = self.clock() + self.config()["lease_timeout"]
        # The person's view of a stalled lease (claunch-i5bqz.22): when the
        # worker last reported a phase, not when the lease would lapse and not
        # its heartbeat — a stalled lease keeps heartbeating.
        lease["last_progress"] = self.clock()
        self._save_leases()
        return {"expires_at": _iso(lease["expires"]), "cancel": False}

    def result(self, rec: dict, lease_id: str, body: dict) -> dict:
        check_protocol(body)
        lease = self._lease(rec, lease_id)
        outcome = body.get("outcome")
        if outcome not in OUTCOMES:
            raise PoolError(400, "bad_request", f"outcome must be one of {', '.join(OUTCOMES)}")
        full = {k: body.get(k) for k in ("outcome", "exit_code", "platform", "commit", "tree",
                                         "duration", "counts", "output_tail", "junit", "origin",
                                         "setup", "junit_mode", "junit_bytes")}
        full["worker_id"] = rec["worker_id"]
        full["worker"] = rec.get("name")
        full["submitted_at"] = _iso(self.clock())
        job = self.jobs.get(lease["job_id"])
        if job is not None:
            # The body first: a job marked done whose body is not on disk
            # would be a result nobody can read back.
            self._write_result(job["job_id"], full)
        self._end_lease(lease, "done", requeue=False)
        if job is not None:
            job["state"] = "done"
            job["result"] = {k: full.get(k) for k in SUMMARY_FIELDS}
            job["acked"] = False
            self._save_leases()
            if self.on_done is not None:
                try:
                    self.on_done(job)
                except Exception:  # noqa: BLE001 -- the scheduler's failure is not the worker's
                    log.exception("worker pool: on_done failed for %s", job["job_id"])
        return {"accepted": True}

    # ---- output and logs (claunch-i5bqz.26) ----------------------------- #

    def upload_log(self, rec: dict, lease_id: str, body: dict) -> dict:
        """A piece of each of a lease's phase streams. Taken from the lease's
        own worker in any state: the last pieces may arrive after the result
        ended it. ``stored`` answers, per phase, how far the daemon has it."""
        check_protocol(body)
        lease = self.leases.get(str(lease_id or ""))
        if lease is None:
            raise PoolError(404, "unknown_lease", f"no lease {lease_id!r}")
        if lease["worker_id"] != rec["worker_id"]:
            raise PoolError(409, "lease_not_yours", f"lease {lease_id} belongs to another worker")
        streams = body.get("streams")
        if not isinstance(streams, list) or not streams:
            raise PoolError(400, "bad_request", "streams must be a non-empty list")
        stored: Dict[str, int] = {}
        refused: Dict[str, int] = {}
        for piece in streams:
            try:
                phase = pool_logs.check_phase(piece.get("phase") if isinstance(piece, dict) else None)
                stored[phase] = self.logs.append_lease(lease["lease_id"], phase, piece)
            except pool_logs.LogError as exc:
                if exc.code != "offset_mismatch":
                    raise PoolError(exc.status, exc.code, exc.message) from None
                refused[phase] = exc.stored  # type: ignore[attr-defined]
        return {"stored": {**stored, **refused}, "refused": sorted(refused),
                "active": lease["state"] == "active"}

    def upload_worker_log(self, rec: dict, body: dict) -> dict:
        check_protocol(body)
        try:
            stored = self.logs.append_worker(rec["worker_id"], body)
        except pool_logs.LogError as exc:
            if exc.code != "offset_mismatch":
                raise PoolError(exc.status, exc.code, exc.message) from None
            return {"stored": exc.stored, "refused": True}  # type: ignore[attr-defined]
        return {"stored": stored, "refused": False}

    def lease_log(self, lease_id: str, phase: Optional[str] = None,
                  offset: Optional[int] = None, limit: int = pool_logs.READ_MAX) -> dict:
        """What a person reads: the phases with output, and one phase's bytes
        (``phase``) or every phase's newest part (none). A lease the registry
        trimmed still answers while its log is kept."""
        try:
            lid = pool_logs.check_id(lease_id, "lease")
            phases = self.logs.lease_phases(lid)
            lease = self.leases.get(lid)
            if lease is None and not phases:
                raise PoolError(404, "unknown_lease", f"no lease {lease_id!r} and no log for it")
            out = {"lease_id": lid, "state": (lease or {}).get("state"),
                   "phase": (lease or {}).get("phase"), "phases": phases}
            if phase is not None:
                out["chunk"] = {"phase": phase, **self.logs.read_lease(lid, phase, offset, limit)}
            else:
                each = max(1024, limit // max(1, len(phases)))
                out["tails"] = [{"phase": p["phase"], **self.logs.read_lease(lid, p["phase"], None, each)}
                                for p in phases]
            return out
        except pool_logs.LogError as exc:
            raise PoolError(exc.status, exc.code, exc.message) from None

    def worker_log(self, worker_id: str, offset: Optional[int] = None,
                   limit: int = pool_logs.READ_MAX) -> dict:
        try:
            wid = pool_logs.check_id(worker_id, "worker")
            if wid not in self.workers:
                raise PoolError(404, "unknown_worker", f"no worker {worker_id!r}")
            return {"worker_id": wid, "chunk": self.logs.read_worker(wid, offset, limit)}
        except pool_logs.LogError as exc:
            raise PoolError(exc.status, exc.code, exc.message) from None

    def sweep_logs(self) -> List[str]:
        """Logs past their keep time or over the total, never a running lease's."""
        active = [lid for lid, lease in self.leases.items() if lease.get("state") == "active"]
        removed = self.logs.sweep(active)
        if removed:
            log.info("worker pool: removed %d log(s): %s", len(removed), ", ".join(removed[:10]))
        return removed

    def _result_file(self, job_id: str) -> Path:
        return results_dir(self.path) / f"{job_id}.json"

    def _write_result(self, job_id: str, full: dict) -> None:
        path = self._result_file(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with atomic.scratch(path) as tmp:
            tmp.write_text(json.dumps(full, ensure_ascii=False), encoding="utf-8")
            atomic.replace(tmp, path)

    def result_body(self, job_id: str) -> Optional[dict]:
        """A finished job's whole result (output_tail and junit included), or
        None once it was acknowledged or was never submitted."""
        try:
            return json.loads(atomic.read_text(self._result_file(job_id)))
        except (FileNotFoundError, ValueError):
            return None

    def pending_results(self) -> List[dict]:
        """Jobs with a result the scheduler has not acknowledged yet, oldest
        first. They survive a restart: the scheduler reads this on start and
        after a missed ``on_done``, and calls :meth:`ack` once it has the result."""
        out = [dict(job) for job in self.jobs.values()
               if job.get("state") == "done" and job.get("acked") is False]
        return sorted(out, key=lambda j: (j.get("result") or {}).get("submitted_at") or "")

    def ack(self, job_id: str) -> bool:
        """The scheduler has the result of ``job_id``: drop its body."""
        job = self.jobs.get(job_id)
        if job is None or job.get("state") != "done" or job.get("acked") is not False:
            return False
        job["acked"] = True
        try:
            self._result_file(job_id).unlink()
        except FileNotFoundError:
            pass
        self._trim()
        self._save_leases()
        return True

    def release(self, rec: dict, lease_id: str, body: dict) -> dict:
        check_protocol(body)
        lease = self._lease(rec, lease_id)
        lease["reason"] = str(body.get("reason") or "")[:200] or None
        self._exclude(lease)
        failed = body.get("checkout_failed")
        if isinstance(failed, dict):
            # claunch-efwmg: the checkout failed the same way in more than one
            # slot. The scheduler runs the request here and keeps this worker
            # off the commit for a while (pool_scheduler.on_requeue).
            error = str(failed.get("error") or "").strip()[:400] or "?"
            attempts = failed.get("attempts")
            attempts = attempts if isinstance(attempts, int) and not isinstance(attempts, bool) \
                and attempts > 0 else None
            lease["checkout_error"] = error
            lease["checkout_attempts"] = attempts
            self._end_lease(lease, "checkout-failed", requeue=True, reason=(
                "checkout failed" + (f" in {attempts} slot(s)" if attempts else "")
                + f" with the same error: {error}"))
        else:
            self._end_lease(lease, "released", requeue=True)
        return {"released": True}

    def _exclude(self, lease: dict) -> None:
        """Not back to the worker that gave the job up (claunch-i5bqz.8):
        with one worker it would take the same job again at once."""
        job = self.jobs.get(lease["job_id"])
        worker_id = lease.get("worker_id")
        if job is None or not worker_id:
            return
        excluded = list(job.get("exclude_workers") or [])
        if worker_id not in excluded:
            job["exclude_workers"] = excluded + [worker_id]

    # ---- a person stopping a lease (claunch-i5bqz.22) --------------------- #

    def intervene(self, lease_id: str, action: str, *, by: str, reason: str = "") -> dict:
        """A person ends an active lease (docs 4.5a): ``return`` hands the job
        back to the queue and keeps the worker off it (the release rule),
        ``skip`` and ``reject`` withdraw it. The worker learns from the next
        progress/heartbeat answer (410 ``lease_gone`` / the cancel list), the
        scheduler from the hook (``on_requeue`` / ``on_stop``)."""
        if action not in INTERVENTIONS:
            raise PoolError(400, "bad_request", f"action must be one of {', '.join(INTERVENTIONS)}")
        lease = self.leases.get(str(lease_id or ""))
        if lease is None:
            raise PoolError(404, "unknown_lease", f"no lease {lease_id!r}")
        if lease["state"] != "active":
            raise PoolError(410, "lease_gone", f"lease {lease_id} is {lease['state']}")
        job = self.jobs.get(lease["job_id"])
        lease["audit"] = {"action": action, "by": str(by or "?")[:120],
                          "at": _iso(self.clock()), "reason": str(reason or "")[:200] or None}
        lease["reason"] = str(reason or "")[:200] or None
        if action == "return":
            self._exclude(lease)
            self._end_lease(lease, "released", requeue=True)
        else:
            self._end_lease(lease, "cancelled", requeue=False)
            if job is not None:
                job["state"] = "withdrawn"
                self._save_leases()
                self._stopped(job, action, reason)
        return {"action": action, "lease": self._lease_view(lease),
                "job": self._job_view(job) if job is not None else None}

    def skip_waiting(self, job_id: str, *, by: str, reason: str = "") -> dict:
        """A person takes a job nobody has taken yet off the queue (skip,
        docs 4.5a). A job a worker holds already is refused (409): its owner
        is stopped through the lease."""
        job = self.jobs.get(str(job_id or ""))
        if job is None:
            raise PoolError(404, "unknown_job", f"no job {job_id!r}")
        if job["state"] == "leased":
            raise PoolError(409, "not_waiting",
                            f"job {job_id} is already leased; stop the lease instead "
                            "(POST /api/pool/leases/{lease_id}/skip)")
        if job["state"] != "queued":
            raise PoolError(410, "job_gone", f"job {job_id} is {job['state']}")
        if job_id in self._queue:
            self._queue.remove(job_id)
        job["state"] = "withdrawn"
        job["audit"] = {"action": "skip", "by": str(by or "?")[:120],
                        "at": _iso(self.clock()), "reason": str(reason or "")[:200] or None}
        self._save_leases()
        self._stopped(job, "skip", reason)
        return {"action": "skip", "job": self._job_view(job)}

    def _stopped(self, job: dict, action: str, reason: str) -> None:
        """The scheduler's hook: the job ended by a person's action rather
        than by its lease ending, so it decides what the request does now."""
        if self.on_stop is None:
            return
        try:
            self.on_stop(job, action, reason)
        except Exception:  # noqa: BLE001 -- the scheduler's failure is not the person's
            log.exception("worker pool: on_stop failed for %s", job.get("job_id"))

    def _time_checkout(self, lease: dict, phase: Optional[str]) -> None:
        """How long the lease's checkout phase took (claunch-efwmg), on the
        daemon's clock: ``checkout_started`` when it enters the phase,
        ``checkout_seconds`` when it leaves it -- for the next phase, or for
        the lease's end, failed or not. The measure the default of
        ``pool_stall_timeout_checkout`` is to be set from."""
        now = self.clock()
        if phase == "checkout" and lease.get("phase") != "checkout":
            lease["checkout_started"] = now
            lease.pop("checkout_seconds", None)
        elif phase != "checkout" and lease.get("phase") == "checkout" \
                and lease.get("checkout_started") is not None \
                and lease.get("checkout_seconds") is None:
            lease["checkout_seconds"] = round(max(0.0, now - float(lease["checkout_started"])), 1)

    def _end_lease(self, lease: dict, state: str, *, requeue: bool,
                   reason: Optional[str] = None) -> None:
        self._time_checkout(lease, None)
        lease["state"] = state
        lease["ended_at"] = _iso(self.clock())
        if reason:
            lease["end_reason"] = reason
        job = self.jobs.get(lease["job_id"])
        if requeue and job is not None and job["state"] == "leased":
            job["state"] = "queued"
            job["requeue_reason"] = reason
            self._queue.insert(0, job["job_id"])
            if self.on_requeue is not None:
                try:
                    self.on_requeue(job)
                except Exception:  # noqa: BLE001
                    log.exception("worker pool: on_requeue failed for %s", job["job_id"])
            self._notify()
        self._trim()
        self._save_leases()

    def _trim(self) -> None:
        ended = [lid for lid, lease in self.leases.items() if lease["state"] != "active"]
        for lid in ended[:-KEEP_FINISHED] if len(ended) > KEEP_FINISHED else []:
            del self.leases[lid]
        # A result nobody acknowledged is kept whatever its age (pending_results).
        finished = [j for j, job in self.jobs.items()
                    if job["state"] == "withdrawn" or (job["state"] == "done" and job.get("acked") is not False)]
        live = {lease["job_id"] for lease in self.leases.values()}
        for jid in finished[:-KEEP_FINISHED] if len(finished) > KEEP_FINISHED else []:
            if jid not in live:
                del self.jobs[jid]

    def stall_limit(self, lease: dict) -> float:
        """Seconds a lease may go without a phase report or output: the
        testing limit in its testing phase, the checkout limit in its checkout
        phase (claunch-efwmg), the other in any other phase."""
        cfg = self.config()
        if lease.get("phase") == "testing":
            return float(cfg.get("stall_timeout_testing") or STALL_TIMEOUT_TESTING)
        if lease.get("phase") == "checkout":
            return float(cfg.get("stall_timeout_checkout") or STALL_TIMEOUT_CHECKOUT)
        return float(cfg.get("stall_timeout") or STALL_TIMEOUT)

    @staticmethod
    def stall_basis(lease: dict) -> float:
        """When the lease last made progress: the later of its last phase
        report, its worker's last output, its issue and the daemon's last
        start. A heartbeat is not in it -- a stalled worker keeps beating
        (claunch-i5bqz.23)."""
        return max(float(lease.get("last_progress") or 0.0),
                   float(lease.get("last_output_at") or 0.0),
                   float(lease.get("issued") or 0.0),
                   float(lease.get("restarted_at") or 0.0))

    def reap(self) -> List[str]:
        """Reclaim every active lease past its expiry or stalled past its
        limit; their ids. A reclaimed lease keeps ``end_reason``."""
        now = self.clock()
        out = []
        for lease in list(self.leases.values()):
            if lease["state"] != "active":
                continue
            if lease["expires"] < now:
                self._end_lease(lease, "expired", requeue=True)
            else:
                still = now - self.stall_basis(lease)
                limit = self.stall_limit(lease)
                if still <= limit:
                    continue
                phase = lease.get("phase") or "no phase"
                self._end_lease(lease, "expired", requeue=True, reason=(
                    f"stalled in {phase}: no phase report or output for {still:.0f}s "
                    f"(limit {limit:.0f}s), the worker still beats"))
            out.append(lease["lease_id"])
        if out:
            log.info("worker pool: reclaimed %d lease(s): %s", len(out), ", ".join(out))
        return out


# ---- HTTP ------------------------------------------------------------------ #

def install(app, router) -> None:
    """Create ``app["worker_pool"]``, add the routes, and run the reaper."""
    from aiohttp import web

    from . import actors

    def _name() -> str:
        import socket

        try:
            state = app["relay_state"]() if "relay_state" in app else None
        except Exception:  # noqa: BLE001
            state = None
        return str((state or {}).get("name") or socket.gethostname())

    pool = WorkerPool(daemon_name=_name)
    app["worker_pool"] = pool

    def error(exc: PoolError) -> web.Response:
        return web.json_response({"error": exc.message, "code": exc.code}, status=exc.status)

    async def body_of(request) -> dict:
        # The app-wide client_max_size is smaller than a result may be (junit
        # up to 4 MiB): read with the pool's own ceiling, as the borrow's
        # result route does (api.h_peer_window_result).
        try:
            body = await request.clone(client_max_size=RESULT_BODY_MAX).json()
        except web.HTTPRequestEntityTooLarge:
            raise PoolError(413, "too_large", f"the body is over {RESULT_BODY_MAX} bytes") from None
        except Exception:  # noqa: BLE001
            raise PoolError(400, "bad_request", "the body must be a JSON object") from None
        if not isinstance(body, dict):
            raise PoolError(400, "bad_request", "the body must be a JSON object")
        return body

    def worker_route(fn, *, auth: bool = True):
        async def handler(request):
            try:
                if not pool.config()["enabled"]:
                    raise PoolError(503, "pool_disabled", "the test worker pool is off (daemon.pool_enabled)")
                if request.content_length and request.content_length > RESULT_BODY_MAX:
                    raise PoolError(413, "too_large", f"the body is over {RESULT_BODY_MAX} bytes")
                body = await body_of(request)
                rec = pool.authenticate(request.headers.get("Authorization")) if auth else None
                out = await fn(request, rec, body)
            except PoolError as exc:
                return error(exc)
            if out is None:
                return web.Response(status=204)
            status, payload = out
            return web.json_response(payload, status=status)
        return handler

    async def h_register(request, rec, body):
        return 202, pool.register(body)

    async def h_register_status(request, rec, body):
        return 200, pool.register_status(body)

    async def h_heartbeat(request, rec, body):
        return 200, pool.heartbeat(rec, body)

    async def h_lease(request, rec, body):
        lease = await pool.claim(rec, body)
        return None if lease is None else (200, {"lease": lease})

    async def h_progress(request, rec, body):
        return 200, pool.progress(rec, request.match_info["lease_id"], body)

    async def h_result(request, rec, body):
        return 200, pool.result(rec, request.match_info["lease_id"], body)

    async def h_release(request, rec, body):
        return 200, pool.release(rec, request.match_info["lease_id"], body)

    async def h_config_result(request, rec, body):
        return 200, pool.config_result(rec, body)

    async def h_lease_log_upload(request, rec, body):
        return 200, pool.upload_log(rec, request.match_info["lease_id"], body)

    async def h_worker_log_upload(request, rec, body):
        return 200, pool.upload_worker_log(rec, body)

    router.add_post("/pool/register", worker_route(h_register, auth=False))
    router.add_post("/pool/register/status", worker_route(h_register_status, auth=False))
    router.add_post("/pool/heartbeat", worker_route(h_heartbeat))
    router.add_post("/pool/lease", worker_route(h_lease))
    router.add_post("/pool/lease/{lease_id}/progress", worker_route(h_progress))
    router.add_post("/pool/lease/{lease_id}/result", worker_route(h_result))
    router.add_post("/pool/lease/{lease_id}/release", worker_route(h_release))
    router.add_post("/pool/config/result", worker_route(h_config_result))
    router.add_post("/pool/lease/{lease_id}/log", worker_route(h_lease_log_upload))
    router.add_post("/pool/worker-log", worker_route(h_worker_log_upload))

    def person_route(fn, what: str = "a worker is approved, rejected, revoked or reconfigured"):
        async def handler(request):
            if actors.from_request(request).get("kind") in (actors.AGENT, actors.CFLOW):
                return error(PoolError(403, "agent_refused",
                                       f"{what} by a person, not by a session"))
            try:
                status, payload = await fn(request)
            except PoolError as exc:
                return error(exc)
            return web.json_response(payload, status=status)
        return handler

    async def h_workers(request):
        workers = pool.list_workers()
        sched = app.get("pool_scheduler")
        for item in workers:
            # Why this worker is not taking work (claunch-i5bqz.23); [] = it is,
            # or the pool has no scheduler.
            rec = pool.workers.get(item["worker_id"])
            item["unassignable"] = sched.unassignable(rec) if sched is not None and rec else []
        return web.json_response({"workers": workers, "settings": pool.config()})

    async def h_leases(request):
        return web.json_response(pool.list_leases())

    def _int_query(request, name: str) -> Optional[int]:
        raw = request.query.get(name)
        if raw in (None, ""):
            return None
        try:
            value = int(raw)
        except ValueError:
            raise PoolError(400, "bad_request", f"{name} must be a whole number") from None
        if value < 0:
            raise PoolError(400, "bad_request", f"{name} must not be negative")
        return value

    async def h_lease_log(request):
        try:
            phase = request.query.get("phase") or None
            if phase is not None:
                pool_logs.check_phase(phase)
            limit = _int_query(request, "limit") or pool_logs.READ_MAX
            return web.json_response(pool.lease_log(request.match_info["lease_id"], phase,
                                                    _int_query(request, "offset"), limit))
        except pool_logs.LogError as exc:
            return error(PoolError(exc.status, exc.code, exc.message))
        except PoolError as exc:
            return error(exc)

    async def h_worker_log(request):
        try:
            limit = _int_query(request, "limit") or pool_logs.READ_MAX
            return web.json_response(pool.worker_log(request.match_info["worker_id"],
                                                     _int_query(request, "offset"), limit))
        except PoolError as exc:
            return error(exc)

    async def h_approve(request):
        return 200, {"worker": pool.approve(request.match_info["worker_id"])}

    async def h_reject(request):
        return 200, {"worker": pool.reject(request.match_info["worker_id"])}

    async def h_revoke(request):
        return 200, {"worker": pool.revoke(request.match_info["worker_id"])}

    async def h_worker_remove(request):
        return 200, pool.remove(request.match_info["worker_id"])

    async def h_lease_remove(request):
        return 200, pool.remove_lease(request.match_info["lease_id"])

    async def h_config(request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise PoolError(400, "bad_request", "the body must be a JSON object")
        return 202, pool.request_config(request.match_info["worker_id"], body)

    # A person stopping a lease or a waiting job (claunch-i5bqz.22, docs 4.5a):
    # return/skip/reject a lease, skip a job nobody took yet. The body is an
    # optional {"reason"}; the actor is kept on the lease/job as its audit.
    async def _reason(request) -> str:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if body is None:
            return ""
        if not isinstance(body, dict):
            raise PoolError(400, "bad_request", "the body must be a JSON object")
        return str(body.get("reason") or "")

    def _actor(request) -> str:
        who = actors.from_request(request)
        return f"{who.get('kind') or '?'}:{who.get('name') or who.get('via') or '?'}"

    def intervene_route(action: str):
        async def handler(request):
            reason = await _reason(request)
            return 200, pool.intervene(request.match_info["lease_id"], action,
                                       by=_actor(request), reason=reason)
        return handler

    async def h_job_skip(request):
        reason = await _reason(request)
        return 200, pool.skip_waiting(request.match_info["job_id"],
                                      by=_actor(request), reason=reason)

    # Per-platform baselines (claunch-i5bqz.5, docs 10.6): kept by the
    # scheduler (daemon/pool_scheduler.py), installed after this module.
    def scheduler():
        sched = app.get("pool_scheduler")
        if sched is None:
            raise PoolError(503, "no_scheduler", "the pool scheduler is not running")
        return sched

    async def h_dispatch(request):
        sched = app.get("pool_scheduler")
        if sched is None:
            return web.json_response({"order": [], "slots": [], "decisions": []})
        return web.json_response(sched.dispatch_state())

    async def h_baselines(request):
        from . import pool_baseline

        sched = app.get("pool_scheduler")
        if sched is None:
            return web.json_response({"baselines": []})
        out = []
        for doc in sched.baselines.all():
            behind = await asyncio.to_thread(sched.behind, doc)
            out.append(pool_baseline.view(doc, behind))
        return web.json_response({"baselines": out})

    async def h_baseline_rerun(request):
        from . import pool_baseline

        sched = scheduler()
        workspace, key = request.match_info["workspace"], request.match_info["platform"]
        who = actors.from_request(request)
        try:
            doc = sched.request_baseline(workspace, key,
                                         by=f"{who.get('kind') or '?'}:{who.get('name') or who.get('via') or '?'}")
        except KeyError:
            raise PoolError(404, "unknown_baseline",
                            f"no baseline of {workspace} on {key} to run again") from None
        if doc is None:
            raise PoolError(409, "already_running",
                            f"a baseline of {workspace} on {key} is already asked for or running")
        if getattr(sched, "_wake", None) is not None:
            sched._wake.set()
        return 202, {"baseline": pool_baseline.view(doc)}

    async def h_baseline_delete(request):
        sched = scheduler()
        workspace, key = request.match_info["workspace"], request.match_info["platform"]
        doc = sched.baselines.get(workspace, key)
        if doc is None:
            raise PoolError(404, "unknown_baseline", f"no baseline of {workspace} on {key}")
        run = doc.get("run") or {}
        if run.get("state") in ("requested", "running"):
            raise PoolError(409, "baseline_running",
                            f"a baseline of {workspace} on {key} is {run.get('state')} "
                            "and cannot be removed")
        sched.baselines.delete(workspace, key)
        sched._demand.pop((workspace, key), None)
        if getattr(sched, "_wake", None) is not None:
            sched._wake.set()
        return 200, {"deleted": True, "workspace": workspace, "platform": key}

    # The refs of requests (claunch-i5bqz.19, docs 10.2): the local
    # refs/claunch/window/* and the remote refs/claunch/pool/* of the known
    # repositories, each live or orphaned. Listing is open; deleting is a
    # person's (a session that finds an orphan asks one to clean it).
    async def h_refs(request):
        return web.json_response(await scheduler().refs_state())

    async def h_refs_cleanup(request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise PoolError(400, "bad_request", "the body must be a JSON object")
        refs = body.get("refs")
        if refs is not None and (not isinstance(refs, list)
                                 or not all(isinstance(r, dict) for r in refs)):
            raise PoolError(400, "bad_request", "refs must be a list of {where, top, ref} or null")
        apply = body.get("apply") is True
        return 200, await scheduler().cleanup_refs(refs, apply=apply)

    router.add_get("/api/pool/refs", h_refs)
    router.add_post("/api/pool/refs/cleanup",
                    person_route(h_refs_cleanup, "pool refs are deleted"))
    router.add_get("/api/pool/dispatch", h_dispatch)
    router.add_get("/api/pool/baselines", h_baselines)
    router.add_post("/api/pool/baselines/{workspace}/{platform}/rerun",
                    person_route(h_baseline_rerun, "a baseline is run again"))
    router.add_delete("/api/pool/baselines/{workspace}/{platform}",
                      person_route(h_baseline_delete, "a baseline record is removed"))

    async def h_setting_get(request):
        return web.json_response(setting_state())

    async def h_setting_set(request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise PoolError(400, "bad_request", "the body must be a JSON object")
        return 200, set_settings(body)

    router.add_get("/api/pool-setting", h_setting_get)
    router.add_put("/api/pool-setting", person_route(h_setting_set, "a pool setting is changed"))
    router.add_get("/api/pool/workers", h_workers)
    router.add_get("/api/pool/leases", h_leases)
    router.add_get("/api/pool/leases/{lease_id}/log", h_lease_log)
    router.add_get("/api/pool/workers/{worker_id}/log", h_worker_log)
    router.add_post("/api/pool/workers/{worker_id}/approve", person_route(h_approve))
    router.add_post("/api/pool/workers/{worker_id}/reject", person_route(h_reject))
    router.add_post("/api/pool/workers/{worker_id}/revoke", person_route(h_revoke))
    router.add_delete("/api/pool/workers/{worker_id}",
                      person_route(h_worker_remove, "a worker record is removed"))
    router.add_delete("/api/pool/leases/{lease_id}",
                      person_route(h_lease_remove, "a lease record is removed"))
    router.add_post("/api/pool/workers/{worker_id}/config", person_route(h_config))
    for _action in INTERVENTIONS:
        router.add_post(f"/api/pool/leases/{{lease_id}}/{_action}",
                        person_route(intervene_route(_action),
                                     "a lease is returned, skipped or rejected by a person, "
                                     "not by a session"))
    router.add_post("/api/pool/jobs/{job_id}/skip",
                    person_route(h_job_skip, "a waiting job is skipped by a person, "
                                             "not by a session"))

    swept = [float("-inf")]

    async def reaper() -> None:
        while True:
            await asyncio.sleep(pool.config()["heartbeat"])
            try:
                pool.reap()
            except Exception:  # noqa: BLE001 -- one bad pass must not end the loop
                log.exception("worker pool: reap failed")
            now = time.monotonic()
            if now - swept[0] >= LOG_SWEEP_EVERY:
                swept[0] = now
                try:
                    await asyncio.to_thread(pool.sweep_logs)
                except Exception:  # noqa: BLE001
                    log.exception("worker pool: log sweep failed")

    async def start(app_) -> None:
        app_["worker_pool_reaper"] = asyncio.ensure_future(reaper())

    async def stop(app_) -> None:
        task = app_.get("worker_pool_reaper")
        if task is not None:
            task.cancel()
            with __import__("contextlib").suppress(asyncio.CancelledError, Exception):
                await task

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
