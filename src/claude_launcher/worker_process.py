"""``claunch worker run``: the test worker process (claunch-i5bqz.2).

One process serves every daemon in the worker's settings file
(``worker_config``, ``daemons[<key>]``). For each daemon a connection task
enrolls (register, then ask for the verdict every heartbeat interval until a
person approves it on the daemon), then sends a heartbeat every interval for
as long as the process runs -- while leases run, and while the budget is full
or the policy refuses work. The protocol is docs/test-worker-pool.md.

A single lease loop takes work. It asks the approved daemons in turn
(round robin, d1): with one daemon it long-polls ``LEASE_WAIT`` seconds, with
several ``SHORT_WAIT`` seconds each, and the daemon that just gave a lease
goes to the back of the turn. Before each ask it reads the machine
(``worker_measure``) with its own leases' load (``worker_usage``) and asks
``worker_policy.evaluate`` with the budget in use; it asks only for the kinds
the remaining budget can hold. A sweep or shard lease costs
``budget.sweep_width`` workers, a targeted one ``budget.targeted_width``.
When the budget is full or the policy says no, no lease is asked for at all
-- the heartbeats go on.

Settings changed by another process (``claunch worker config set``, the
settings page, or a daemon's request applied here) are picked up without a
restart: the file's mtime and size are checked on every decision. A policy
change never stops a running lease; it only refuses new ones.

A remote change (heartbeat ``config_change``) is applied with the key of the
connection it arrived on as the daemon's name (d2): the authenticated
connection is the origin, and the worker does not know the name a daemon
calls itself. ``last_change.by`` records that key.

Every heartbeat round the process writes ``worker_status`` so the settings
page and ``claunch worker config`` show the decision it made.

The process's own log (``claunch.worker`` and ``claude_launcher``: a daemon's
status and errors as they change, policy decisions as they change, lease
starts and ends, exceptions) is kept by ``worker_logs.WorkerLog`` and sent to
each approved daemon after its heartbeat (claunch-i5bqz.26).
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from . import worker_config as wc
from . import worker_lease as wl
from . import worker_logs, worker_slots
from . import worker_measure as wm
from . import worker_policy as wp
from . import worker_status as ws
from . import worker_transport as wt
from . import worker_usage as wu

log = logging.getLogger("claunch.worker")

PROTOCOL = 1
#: Long-poll wait when one daemon is approved (the daemon caps it at 25 s,
#: under the relay's 30 s call ceiling).
LEASE_WAIT = 25
#: Long-poll wait per daemon when several are approved and asked in turn.
SHORT_WAIT = 2
#: Heartbeat interval until a daemon names its own (``pool_heartbeat``).
DEFAULT_INTERVAL = 15.0
#: A daemon unreachable this long has reclaimed the leases it gave (its
#: ``pool_lease_timeout`` is 60 s by default): their runs stop.
DISCONNECT_AFTER = 60.0
#: How long one machine reading is reused (a reading takes half a second).
READING_TTL = 5.0
#: Pause of the lease loop when there is nothing it may ask for.
IDLE_PAUSE = 2.0
#: A job this worker released (no commit, tree mismatch, no workspace) is
#: released again at once, without a fetch, when the same daemon grants it
#: within this many seconds. Kept for daemons from before claunch-i5bqz.8:
#: those put a released job back at the head of the queue without excluding
#: the worker that released it (exclude_workers), so without this the worker
#: would fetch and check out the same job in a loop. A daemon with .8 does
#: not grant it back, and this never fires.
RELEASE_COOLDOWN = 300.0


def lease_width(kind: str, budget: wp.Budget) -> int:
    return int(budget.sweep_width if kind in ("sweep", "shard") else budget.targeted_width)


def affordable_kinds(budget: wp.Budget, used: int) -> List[str]:
    """The lease kinds the budget left over can hold."""
    free = budget.total - used
    return [k for k in wl.KINDS if lease_width(k, budget) <= free]


def _transport_key(entry: dict) -> tuple:
    """The settings that decide which transport a daemon entry needs. A change
    to any other field (remote_edit, name, token of a LAN daemon) keeps the
    connection and its transport."""
    relay = entry.get("relay") if isinstance(entry.get("relay"), dict) else {}
    return (wc.effective_verify_tls(entry), entry.get("url"),
            relay.get("url"), relay.get("token"), relay.get("backend"))


class Connection:
    """One daemon of the settings file and what the process knows of it."""

    def __init__(self, key: str, entry: dict, transport) -> None:
        self.key = key
        self.entry = entry
        self.transport = transport
        self.transport_key: tuple = ()
        self.status = entry.get("status") or "new"
        self.error = ""
        self.interval = DEFAULT_INTERVAL
        self.last_ok: Optional[float] = None
        self.task: Optional[asyncio.Task] = None
        self.answered: Dict[str, dict] = {}  # change_id -> the result sent

    @property
    def token(self) -> Optional[str]:
        return self.entry.get("token") or None

    def view(self) -> dict:
        return {"status": self.status, "transport": getattr(self.transport, "kind", "?"),
                "error": self.error or None, "worker_id": self.entry.get("worker_id"),
                "interval": self.interval}


class Running:
    """A lease being run and where it came from."""

    def __init__(self, conn: Connection, run: wl.LeaseRun, width: int) -> None:
        self.conn = conn
        self.run = run
        self.width = width
        self.task: Optional[asyncio.Task] = None
        self.why_stopped: Optional[str] = None


class WorkerProcess:
    def __init__(self, name: str, *,
                 config_file: Optional[Path] = None,
                 status_file: Optional[Path] = None,
                 measure: Callable[[], wp.Reading] = lambda: wm.measure(interval=0.5),
                 meter: Optional[wu.UsageMeter] = None,
                 disk: Optional[Callable[[], tuple]] = None,
                 slots_root: Optional[Path] = None,
                 transport_for: Optional[Callable[[str, dict], Any]] = None,
                 lease_factory: Callable[..., wl.LeaseRun] = wl.LeaseRun,
                 platform: Optional[dict] = None,
                 clock: Callable[[], float] = time.monotonic,
                 short_wait: int = SHORT_WAIT,
                 lease_wait: int = LEASE_WAIT,
                 disconnect_after: float = DISCONNECT_AFTER,
                 idle_pause: float = IDLE_PAUSE) -> None:
        self.name = name
        self.config_file = config_file
        self.status_file = status_file
        self._measure = measure
        self._meter = meter or wu.UsageMeter()
        self.slots_root = slots_root
        self._disk = disk or (lambda: worker_slots.disk_free(self.slots_root))
        self._hub: Optional[wt.RelayHub] = None
        self._transport_for = transport_for or self._default_transport
        self._lease_factory = lease_factory
        self.platform = platform or wl.platform_info()
        self._clock = clock
        self.short_wait = short_wait
        self.lease_wait = lease_wait
        self.disconnect_after = disconnect_after
        self.idle_pause = idle_pause
        self.conns: Dict[str, Connection] = {}
        self.running: Dict[str, Running] = {}
        self.released: Dict[tuple, float] = {}  # (daemon key, job_id) -> when
        self.cfg: Dict[str, Any] = wc.defaults()
        self._stamp: Optional[tuple] = None
        self._turn: List[str] = []
        self._reading: Optional[wp.Reading] = None
        self._reading_at = 0.0
        self.decision: Optional[wp.Decision] = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self.started_at = time.time()
        self.logbook = worker_logs.WorkerLog()

    # ---- settings ------------------------------------------------------- #

    def _default_transport(self, key: str, entry: dict):
        def hub() -> wt.RelayHub:
            if self._hub is None:
                self._hub = wt.RelayHub(self.name)
            return self._hub
        return wt.transport_for(entry, hub)

    def _file(self) -> Path:
        return self.config_file or wc.path()

    def reload(self, *, force: bool = False) -> bool:
        """Read the settings file again when it changed (mtime, size).
        Returns whether it was read."""
        try:
            st = self._file().stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if not force and stamp == self._stamp:
            return False
        try:
            self.cfg = wc.load(self.config_file)
        except wc.ConfigError as exc:
            log.warning("worker settings unreadable, keeping the last ones: %s", exc)
            return False
        self._stamp = stamp
        self._sync_connections()
        return True

    def _sync_connections(self) -> None:
        wanted = self.cfg["daemons"]
        for key in list(self.conns):
            if key not in wanted:
                conn = self.conns.pop(key)
                if conn.task:
                    conn.task.cancel()
                self._stop_leases(conn, "the daemon was removed from the worker's settings")
                self.logbook.forget(key)
        for key, entry in wanted.items():
            conn = self.conns.get(key)
            if conn is not None:
                if _transport_key(entry) != conn.transport_key:
                    self._rebuild_transport(conn, entry)
                conn.entry = entry
                continue
            if not (entry.get("url") or entry.get("relay")):
                continue  # a remote_edit switch with no connection
            try:
                transport = self._transport_for(key, entry)
            except ValueError as exc:
                log.warning("daemon %s: %s", key, exc)
                continue
            conn = Connection(key, entry, transport)
            conn.transport_key = _transport_key(entry)
            self.conns[key] = conn
            self._turn.append(key)
            if self._loop_running():
                conn.task = asyncio.ensure_future(self._connection(conn))

    def _rebuild_transport(self, conn: "Connection", entry: dict) -> None:
        """Swap the connection's transport for one built from ``entry``. The
        connection itself stays: its registration, status and running leases
        are kept. The old LAN session is closed; an old relay uplink is
        replaced by the next call (RelayHub.uplink stops the stale one)."""
        try:
            transport = self._transport_for(conn.key, entry)
        except ValueError as exc:
            log.warning("daemon %s: %s", conn.key, exc)
            return
        old, conn.transport = conn.transport, transport
        conn.transport_key = _transport_key(entry)
        close = getattr(old, "close", None)
        if close is not None and self._loop_running():
            asyncio.ensure_future(close())

    @staticmethod
    def _loop_running() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def _save_entry(self, key: str, **fields) -> None:
        """Write fields of one daemon entry, under the settings lock."""
        def change(cfg):
            entry = cfg["daemons"].get(key)
            if entry is None:
                return None
            for k, v in fields.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            return cfg
        self.cfg = wc.update(change, self.config_file)
        try:
            st = self._file().stat()
            self._stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass
        conn = self.conns.get(key)
        if conn is not None and key in self.cfg["daemons"]:
            conn.entry = self.cfg["daemons"][key]

    # ---- policy and budget ---------------------------------------------- #

    def policy(self) -> wp.Policy:
        return wc.to_policy(self.cfg)

    def budget(self, reading: Optional[wp.Reading] = None) -> wp.Budget:
        cpus = reading.cpus if reading else None
        return wp.resolve_budget(self.policy(), cpus)

    def used(self) -> int:
        return sum(r.width for r in self.running.values())

    async def reading(self) -> wp.Reading:
        now = self._clock()
        if self._reading is None or now - self._reading_at > READING_TTL:
            base = await asyncio.to_thread(self._measure)
            pids = [p for r in self.running.values() for p in r.run.pids()]
            own_cpu, own_mem = self._meter.sample(pids)
            self._reading = dataclasses.replace(base, own_cpu_pct=own_cpu, own_mem_mb=own_mem)
            self._reading_at = now
        return self._reading

    async def reading_with_disk(self) -> wp.Reading:
        """:meth:`reading` with free disk measured now, not cached: the disk
        check holds before every lease (claunch-f4ucp), and a lease that
        just started may already have written gigabytes."""
        reading = await self.reading()
        free, where = await asyncio.to_thread(self._disk)
        self._reading = dataclasses.replace(reading, disk_free_mb=free, disk_path=where or "")
        return self._reading

    async def decide(self) -> wp.Decision:
        self.reload()
        reading = await self.reading_with_disk()
        before = self.decision
        self.decision = wp.evaluate(self.policy(), reading, active_workers=self.used())
        if self.decision.code == "low_disk" and await self._free_disk():
            reading = await self.reading_with_disk()
            self.decision = wp.evaluate(self.policy(), reading, active_workers=self.used())
        d = self.decision
        if before is None or (before.accept, before.code) != (d.accept, d.code):
            log.info("policy: %s", "takes work" if d.accept else f"takes no work ({d.code}): {d.reason}")
        return self.decision

    async def _free_disk(self) -> bool:
        """Below ``min_free_disk_mb``: remove free checkout slots, oldest use
        first, until the volume has enough (claunch-f4ucp). True when any
        slot went. A slot a lease holds is never touched."""
        need = float(self.cfg.get("min_free_disk_mb") or 0)

        def free() -> Optional[float]:
            return self._disk()[0]

        removed = await asyncio.to_thread(
            worker_slots.prune_for_disk, need, lambda line: log.info("checkout slots: %s", line),
            root=self.slots_root, free=free)
        return bool(removed)

    async def prune_idle(self) -> None:
        """Remove free slots unused for ``slot_idle_days`` (claunch-f4ucp)."""
        days = float(self.cfg.get("slot_idle_days") or 0)
        if days <= 0:
            return
        try:
            await asyncio.to_thread(worker_slots.prune_idle, days,
                                    lambda line: log.info("checkout slots: %s", line),
                                    root=self.slots_root)
        except Exception as exc:  # noqa: BLE001
            log.warning("checkout slots: idle prune: %s", exc)

    def disk_doc(self) -> Optional[dict]:
        """Free disk on the slots volume and the threshold, for the heartbeat
        and the status file (claunch-f4ucp); None before the first reading."""
        r = self._reading
        if r is None:
            return None
        return {"free_mb": None if r.disk_free_mb is None else round(r.disk_free_mb),
                "min_free_mb": self.cfg.get("min_free_disk_mb"),
                "path": r.disk_path or None,
                "low": wp.low_disk(self.policy(), r)}

    def policy_state(self) -> dict:
        d = self.decision
        return {"mode": self.cfg["mode"], "eligible": bool(d and d.accept),
                "reasons": [] if d is None or d.accept else [d.reason],
                "code": d.code if d else None,
                # claunch-i5bqz.6 CONTRACT: whether this platform has an input-idle signal.
                "input_idle_signal": bool(d.input_idle_signal) if d else None}

    # ---- the daemon calls ----------------------------------------------- #

    async def _call(self, conn: Connection, path: str, body: dict, *,
                    auth: bool = True, timeout: float = wt.CALL_TIMEOUT) -> tuple:
        status, answer = await conn.transport.call(
            path, body, token=conn.token if auth else None, timeout=timeout)
        conn.last_ok = self._clock()
        return status, answer

    def _platform_doc(self) -> dict:
        return dict(self.platform)

    def _budget_doc(self) -> dict:
        b = self.budget(self._reading)
        return {"total": b.total, "sweep_width": b.sweep_width, "targeted_width": b.targeted_width}

    @staticmethod
    def _transport_kind(conn: Connection) -> Optional[str]:
        """``lan`` | ``relay`` (claunch-i5bqz.6 CONTRACT): the daemon cannot
        tell the two apart from the request address."""
        kind = getattr(conn.transport, "kind", None)
        return kind if kind in ("lan", "relay") else None

    def _started_iso(self) -> str:
        """When this process started, fixed at construction: every heartbeat of
        one process carries the same value, a restart carries a new one."""
        return datetime.fromtimestamp(self.started_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _workspaces(self) -> List[str]:
        return sorted(self.cfg.get("workspaces") or {})

    async def _enroll(self, conn: Connection) -> bool:
        """Register and wait for the verdict. True once approved with a token."""
        entry = conn.entry
        if entry.get("worker_id") and entry.get("token") and conn.status == "approved":
            return True
        if not entry.get("worker_id") or not entry.get("enroll_secret"):
            secret = secrets.token_urlsafe(32)
            status, answer = await self._call(conn, "/pool/register", {
                "protocol": PROTOCOL, "name": self.name, "platform": self._platform_doc(),
                "version": __version__, "workspaces": self._workspaces(),
                "budget": self._budget_doc(), "enroll_secret": secret,
                "transport": self._transport_kind(conn),
                "process_started_at": self._started_iso(),
            }, auth=False)
            if status != 202:
                conn.status, conn.error = "error", f"register: HTTP {status} {answer.get('code') or ''}"
                return False
            self._save_entry(conn.key, worker_id=answer["worker_id"], enroll_secret=secret,
                             token=None, status="pending")
            conn.status, conn.error = "pending", ""
        status, answer = await self._call(conn, "/pool/register/status", {
            "protocol": PROTOCOL, "worker_id": conn.entry["worker_id"],
            "enroll_secret": conn.entry["enroll_secret"]}, auth=False)
        if status == 404 or (status == 401 and answer.get("code") == "token_mismatch"):
            # The daemon lost the record or never had it: register again.
            self._save_entry(conn.key, worker_id=None, enroll_secret=None, token=None, status=None)
            conn.status, conn.error = "new", f"register/status: {answer.get('code') or status}"
            return False
        if status != 200:
            conn.status, conn.error = "error", f"register/status: HTTP {status}"
            return False
        verdict = answer.get("status")
        if verdict == "approved" and answer.get("token"):
            self._save_entry(conn.key, token=answer["token"], status="approved")
            conn.status, conn.error = "approved", ""
            return True
        if verdict == "approved":
            if conn.token:
                conn.status = "approved"
                return True
            # Approved, but the token was delivered and used once already and
            # this worker lost it: only a new registration helps (2.3).
            self._save_entry(conn.key, worker_id=None, enroll_secret=None, status=None)
            conn.status, conn.error = "new", "the token was lost; registering again"
            return False
        if verdict in ("rejected", "revoked"):
            self._save_entry(conn.key, status=verdict)
            conn.status, conn.error = verdict, f"the daemon {verdict} this worker"
            return False
        conn.status = "pending"
        return False

    def _heartbeat_body(self, conn: Connection) -> dict:
        return {
            "protocol": PROTOCOL,
            "version": __version__,
            "platform": self._platform_doc(),
            "workspaces": self._workspaces(),
            "budget": self._budget_doc(),
            "transport": self._transport_kind(conn),
            "process_started_at": self._started_iso(),
            "policy_state": self.policy_state(),
            "disk": self.disk_doc(),
            "config": wc.remote_view(self.cfg),
            "last_change": copy.deepcopy(self.cfg.get("last_change")),
            "remote_edit": bool(conn.entry.get("remote_edit", True)),
            "leases": [self._lease_entry(lid, r) for lid, r in self.running.items() if r.conn is conn],
        }

    @staticmethod
    def _lease_entry(lease_id: str, r) -> dict:
        """A running lease in the heartbeat: its phase, the .23 facts
        (output_idle, proc_alive) and ``activity`` (claunch-i5bqz.26.1)."""
        out = {"lease_id": lease_id, "phase": r.run.phase,
               **getattr(r.run, "progress_facts", dict)()}
        activity = getattr(r.run, "activity", None)
        if activity is not None:
            out["activity"] = activity()
        return out

    async def _heartbeat(self, conn: Connection) -> None:
        status, answer = await self._call(conn, "/pool/heartbeat", self._heartbeat_body(conn))
        if status == 403 or (status == 401):
            code = answer.get("code") or str(status)
            self._save_entry(conn.key, status="revoked" if status == 403 else None,
                             token=None if status == 401 else conn.token)
            conn.status = "revoked" if status == 403 else "new"
            conn.error = f"heartbeat refused: {code}"
            self._stop_leases(conn, f"the daemon refused this worker ({code})")
            return
        if status != 200:
            conn.error = f"heartbeat: HTTP {status} {answer.get('code') or ''}".strip()
            return
        conn.error = ""
        try:
            conn.interval = max(1.0, float(answer.get("interval") or conn.interval))
        except (TypeError, ValueError):
            pass
        for lid in answer.get("cancel") or []:
            run = self.running.get(lid)
            if run is not None and run.conn is conn:
                self._halt(run, "the daemon cancelled the lease")
        change = answer.get("config_change")
        if isinstance(change, dict) and change.get("change_id"):
            await self._apply_change(conn, change)

    async def _apply_change(self, conn: Connection, change: dict) -> None:
        cid = str(change["change_id"])
        result = conn.answered.get(cid)
        if result is None:
            # d2: the daemon is the connection the request arrived on.
            request = {"daemon": conn.key, "set": change.get("set")}
            refused: List[dict] = []

            def edit(cfg):
                new, reasons = wc.apply_remote_change(cfg, request)
                refused.extend(reasons)
                return None if reasons else new

            try:
                self.cfg = wc.update(edit, self.config_file)
            except wc.ConfigError as exc:
                refused.append(wc.rejection("bad_request", None, f"settings unusable: {exc}"))
            self.reload(force=True)
            result = {"protocol": PROTOCOL, "change_id": cid, "applied": not refused,
                      "reasons": refused, "config": wc.remote_view(self.cfg),
                      "last_change": copy.deepcopy(self.cfg.get("last_change"))}
            conn.answered[cid] = result
        status, _ = await self._call(conn, "/pool/config/result", result)
        if status in (200, 404):
            conn.answered.pop(cid, None)

    async def _connection(self, conn: Connection) -> None:
        """Enroll, then heartbeat every interval until the process stops."""
        while not self._stop.is_set():
            before = (conn.status, conn.error)
            logged = False
            try:
                if conn.status in ("rejected", "revoked"):
                    return
                if conn.status != "approved":
                    await self._enroll(conn)
                if conn.status == "approved":
                    await self._heartbeat(conn)
                    self._wake.set()
                    self.logbook.secrets([conn.token or "", conn.entry.get("enroll_secret") or ""])
                    await self.logbook.upload(conn.key, lambda path, body: self._call(conn, path, body))
            except wt.Unreachable as exc:
                conn.error = str(exc)
                if conn.last_ok is not None and self._clock() - conn.last_ok > self.disconnect_after:
                    self._stop_leases(conn, f"the daemon was unreachable for "
                                            f"{self.disconnect_after:.0f}s")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- keep the connection alive
                log.warning("daemon %s: %s", conn.key, exc, exc_info=True)
                conn.error = str(exc)
                logged = True
            self._log_change(conn, before, logged)
            self.write_status()
            try:
                await asyncio.wait_for(self._stop.wait(), conn.interval)
            except asyncio.TimeoutError:
                pass

    @staticmethod
    def _log_change(conn: Connection, before: tuple, logged: bool) -> None:
        """A daemon's status or error, in the worker log when it changes
        (not every heartbeat: an unreachable daemon would fill it)."""
        status, error = before
        if conn.status != status:
            log.info("daemon %s: %s -> %s", conn.key, status, conn.status)
        if conn.error and conn.error != error and not logged:
            log.warning("daemon %s: %s", conn.key, conn.error)
        elif error and not conn.error:
            log.info("daemon %s: answering again", conn.key)

    # ---- leases --------------------------------------------------------- #

    def _approved(self) -> List[Connection]:
        return [self.conns[k] for k in self._turn
                if k in self.conns and self.conns[k].status == "approved"]

    async def lease_round(self) -> Optional[str]:
        """One turn of the lease loop. Returns the lease id taken, or None."""
        decision = await self.decide()
        if not decision.accept:
            return None
        budget = self.budget(self._reading)
        kinds = affordable_kinds(budget, self.used())
        if not kinds:
            return None
        approved = self._approved()
        if not approved:
            return None
        wait = self.lease_wait if len(approved) == 1 else self.short_wait
        workspaces = self._workspaces()
        for conn in approved:
            try:
                status, answer = await self._call(conn, "/pool/lease", {
                    "protocol": PROTOCOL, "wait": wait, "kinds": kinds,
                    "workspaces": workspaces}, timeout=wait + 10)
            except wt.Unreachable as exc:
                conn.error = str(exc)
                self._rotate(conn.key)
                continue
            self._rotate(conn.key)
            if status == 200 and isinstance(answer.get("lease"), dict):
                lease = answer["lease"]
                if self._released_before(conn, lease):
                    await self._release_again(conn, lease)
                    return None
                return self._start(conn, lease, budget)
            if status not in (200, 204):
                conn.error = f"lease: HTTP {status} {answer.get('code') or ''}".strip()
        return None

    def _rotate(self, key: str) -> None:
        if key in self._turn:
            self._turn.remove(key)
            self._turn.append(key)

    def _released_before(self, conn: Connection, lease: dict) -> bool:
        now = self._clock()
        for key, at in list(self.released.items()):
            if now - at > RELEASE_COOLDOWN:
                del self.released[key]
        job_id = (lease.get("job") or {}).get("job_id") or lease.get("job_id")
        return bool(job_id) and (conn.key, job_id) in self.released

    async def _release_again(self, conn: Connection, lease: dict) -> None:
        try:
            await self._call(conn, f"/pool/lease/{lease['lease_id']}/release", {
                "protocol": PROTOCOL,
                "reason": "this worker released this job a moment ago and cannot run it"})
        except wt.Unreachable as exc:
            conn.error = str(exc)

    def _start(self, conn: Connection, lease: dict, budget: wp.Budget) -> str:
        job = lease.get("job") or {}
        kind = job.get("kind") or "targeted"
        width = lease_width(kind, budget)

        async def post(path: str, body: dict) -> tuple:
            if path.endswith("/release") and job.get("job_id"):
                # Recorded before the call: the daemon requeues the job and
                # may grant it again before this run has finished its cleanup.
                self.released[(conn.key, job["job_id"])] = self._clock()
            return await self._call(conn, path, body)

        run = self._lease_factory(lease, post=post,
                                  workspace=(self.cfg.get("workspaces") or {}).get(job.get("workspace")),
                                  width=width, platform=self._platform_doc(),
                                  uv_system_certs=bool(self.cfg.get("uv_system_certs")),
                                  secrets=[c.token for c in self.conns.values() if c.token],
                                  allow_commands=self.cfg.get("allow_commands") is not False)
        entry = Running(conn, run, width)
        lid = str(lease["lease_id"])
        log.info("lease %s: %s job %s of %s from %s", lid, kind, job.get("job_id"),
                 job.get("workspace"), conn.key)
        self.running[lid] = entry
        entry.task = asyncio.ensure_future(self._drive(lid, entry))
        self.write_status()
        return lid

    async def _drive(self, lid: str, entry: Running) -> None:
        try:
            verdict = await entry.run.run()
            log.info("lease %s: %s", lid, verdict)

        except asyncio.CancelledError:
            log.info("lease %s stopped: %s", lid, entry.why_stopped or "cancelled")
        except Exception as exc:  # noqa: BLE001
            log.warning("lease %s: %s", lid, exc)
        finally:
            self.running.pop(lid, None)
            self._wake.set()
            self.write_status()
            if not self._stop.is_set():
                # The lease gave its slot back: slots nobody used for
                # slot_idle_days go now (claunch-f4ucp).
                asyncio.ensure_future(self.prune_idle())

    def _halt(self, entry: Running, why: str) -> None:
        entry.why_stopped = why
        if entry.task is not None and not entry.task.done():
            entry.task.cancel()

    def _stop_leases(self, conn: Connection, why: str) -> None:
        for entry in list(self.running.values()):
            if entry.conn is conn:
                self._halt(entry, why)

    async def _lease_loop(self) -> None:
        while not self._stop.is_set():
            taken = None
            try:
                taken = await self.lease_round()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("lease loop: %s", exc)
            if taken is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), self.idle_pause)
                except asyncio.TimeoutError:
                    pass

    # ---- status --------------------------------------------------------- #

    def status_doc(self) -> dict:
        intervals = [c.interval for c in self.conns.values()] or [DEFAULT_INTERVAL]
        return {
            "pid": os.getpid(),
            "worker": self.name,
            "written_at": time.time(),
            "started_at": self.started_at,
            "interval": min(intervals),
            "decision": self.decision.to_dict() if self.decision else None,
            "disk": self.disk_doc(),
            "active_workers": self.used(),
            "budget": self._budget_doc(),
            "platform": self._platform_doc(),
            "daemons": {k: c.view() for k, c in self.conns.items()},
            "leases": [{"lease_id": lid, "daemon": r.conn.key, "kind": r.run.kind,
                        "phase": r.run.phase, "width": r.width}
                       for lid, r in self.running.items()],
        }

    def write_status(self) -> None:
        try:
            ws.write(self.status_doc(), self.status_file)
        except OSError as exc:
            log.debug("status file not written: %s", exc)

    # ---- lifecycle ------------------------------------------------------ #

    async def run(self) -> None:
        loggers = [logging.getLogger("claunch.worker"), logging.getLogger("claude_launcher")]
        for logger in loggers:
            logger.addHandler(self.logbook)
        try:
            await self._run()
        finally:
            for logger in loggers:
                logger.removeHandler(self.logbook)

    async def _run(self) -> None:
        self.reload(force=True)
        # Slots of workspaces the worker no longer has, and slots an earlier
        # run could not remove (claunch-i5bqz.41).
        await asyncio.to_thread(worker_slots.prune, list(self.cfg["workspaces"]),
                                lambda line: log.info("checkout slots: %s", line),
                                root=self.slots_root)
        await self.prune_idle()
        for conn in self.conns.values():
            if conn.task is None:
                conn.task = asyncio.ensure_future(self._connection(conn))
        loop = asyncio.ensure_future(self._lease_loop())
        try:
            await self._stop.wait()
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            await self.shutdown()

    def stop(self) -> None:
        self._stop.set()

    async def shutdown(self) -> None:
        """Give back the leases still running, stop the connections."""
        entries = list(self.running.items())
        for _, entry in entries:
            self._halt(entry, "the worker is stopping")
        if entries:
            await asyncio.gather(*(e.task for _, e in entries if e.task), return_exceptions=True)
        for lid, entry in entries:
            try:
                await self._call(entry.conn, f"/pool/lease/{lid}/release",
                                 {"protocol": PROTOCOL, "reason": "the worker is stopping"},
                                 timeout=10)
            except Exception:  # noqa: BLE001
                pass
        for conn in self.conns.values():
            if conn.task:
                conn.task.cancel()
        tasks = [c.task for c in self.conns.values() if c.task]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for conn in self.conns.values():
            await conn.transport.close()
        if self._hub is not None:
            await self._hub.close()
        ws.remove(self.status_file, pid=os.getpid())
