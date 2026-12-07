"""CPU time of the daemon's thread pools, by what was submitted and who submitted it (claunch-t7d3w).

The two pools of :mod:`daemon.pools` (``interactive``, the loop's default
executor, and ``background``) used 1.0-2.7 cores in bursts while only the rail
build (34 % of one core) could be named. A stack dump does not help: it lands
between jobs, where every worker sits in ``queue.get``. So the pools count
instead. Each job submitted to a metered pool is wrapped so the worker reads
``time.thread_time()`` (its own CPU) and ``time.perf_counter()`` before and
after the call, and adds the difference to one row.

A row's key is ``(target, via)``:

* ``target`` -- the callable that ran, unwrapped from ``functools.partial`` and
  ``Context.run`` (``asyncio.to_thread`` and :func:`pools.background` wrap
  every call in both), as ``module.qualname``; a lambda gets ``:line``.
* ``via`` -- the frame that submitted it, found on the submitting thread by
  walking at most ``VIA_DEPTH`` frames up from ``submit`` and skipping
  asyncio, ``concurrent.futures``, ``functools``, ``threading``,
  :mod:`daemon.pools` and this module. A shared helper that many handlers hand to the pool (one
  ``target``) splits into one row per handler this way.

Cost per job: on the submitting thread (the event loop, mostly) one
``perf_counter`` and a walk of a few frames whose verdict is cached per code
object; on the worker two reads of its CPU clock and two ``perf_counter``
reads, the name lookup and two locks.

Jobs still running (claunch-eqqo5): every read of the rows (a snapshot, a log
window) first reads each running job's thread CPU clock
(``pthread_getcpuclockid``, the clock ``time.thread_time`` reads on that
thread) and adds what it spent since the last read to the job's row. When the
job ends only the rest is added, so a job's CPU is spread over the windows it
ran in and the windows sum to its whole CPU. Where that clock cannot be read
from another thread the job is counted at its end as before.

``pool_thread_cpu_s`` is the CPU of the pool's own threads read from
``/proc/self/task/<tid>/stat``; ``coverage`` divides the attributed seconds by
it. It is a share of *these pools' threads*, not of the process -- other
threads (the shared-reads ``builder``, the MCP pools, the screen renderer) are
outside both numbers. ``sessions-assemble`` (the session list's one-thread
pool, :func:`daemon.pools.sessions_assemble`) is a metered pool of its own.

Per request: a job submitted while :data:`REQUEST_WORK` holds a
:class:`RequestWork` (the slow-request middleware sets one per HTTP request,
daemon/slow_requests.py) adds its run and queue-wait seconds to it, so a slow
request's log line can say how much of it was spent in a pool.

Turn it off with ``CLAUNCH_EXECUTOR_METER=0``: the pools are then plain
``ThreadPoolExecutor`` and nothing is counted.
"""

from __future__ import annotations

import contextvars
import functools
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

ENV = "CLAUNCH_EXECUTOR_METER"
_OFF_VALUES = {"0", "off", "false", "no"}

#: Frames walked up from ``submit`` looking for the submitter. The project
#: frame is three or four up (``submit`` <- ``run_in_executor`` <-
#: ``to_thread`` <- handler); eight leaves room for a wrapper or two.
VIA_DEPTH = 8

#: The HTTP request's :class:`RequestWork` while its handler runs, else None.
#: Read on the submitting thread in :meth:`MeteredThreadPoolExecutor.submit`,
#: so ``run_in_executor`` (which copies no context) is counted too.
REQUEST_WORK: "contextvars.ContextVar[Optional[RequestWork]]" = contextvars.ContextVar(
    "claunch_request_work", default=None)

#: Rows a log window lists per pool.
LOG_ROWS = 10

_PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SKIP_FILES = {
    os.path.abspath(__file__),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "pools.py"),
}
_SKIP_DIRS = tuple(
    os.path.dirname(os.path.abspath(m.__file__)) + os.sep
    for m in (__import__("asyncio"), __import__("concurrent.futures"))
)
_SKIP_FILES.add(os.path.abspath(functools.__file__))
_SKIP_FILES.add(os.path.abspath(threading.__file__))

#: code object -> its row label, or ``_SKIP`` for plumbing (asyncio,
#: ``concurrent.futures``, ``functools``, the pool modules).
_VERDICT: Dict[Any, object] = {}
_SKIP = object()


def enabled_from_env() -> bool:
    """On unless ``CLAUNCH_EXECUTOR_METER`` names an off value."""
    return os.environ.get(ENV, "").strip().lower() not in _OFF_VALUES


def _short_module(module: Optional[str]) -> str:
    if not module:
        return "?"
    return module[len("claude_launcher."):] if module.startswith("claude_launcher.") else module


def _code_verdict(code) -> object:
    """``_SKIP`` for plumbing frames, else the frame's label (cached per code object).

    This package's frames are named by module path (``daemon.api.h_x``); any
    other file by its base name, so a frame outside the package (a test, a
    tool) still names itself rather than being passed over.
    """
    try:
        return _VERDICT[code]
    except KeyError:
        pass
    path = os.path.abspath(code.co_filename)
    if path in _SKIP_FILES or path.startswith(_SKIP_DIRS):
        verdict: object = _SKIP
    else:
        if path.startswith(_PKG_ROOT + os.sep):
            rel = os.path.relpath(path, os.path.dirname(_PKG_ROOT))
            module = _short_module(os.path.splitext(rel)[0].replace(os.sep, "."))
        else:
            module = os.path.splitext(os.path.basename(path))[0]
        verdict = f"{module}.{getattr(code, 'co_qualname', code.co_name)}"
    _VERDICT[code] = verdict  # type: ignore[assignment]
    return verdict


def caller_site(start: int = 2, depth: int = VIA_DEPTH) -> str:
    """The first frame of this package above the plumbing, as ``module.qualname``.

    ``start`` frames are skipped outright (this function and ``submit``).
    Returns ``"?"`` when no package frame is found within ``depth``.
    """
    try:
        frame = sys._getframe(start)
    except ValueError:
        return "?"
    for _ in range(depth):
        if frame is None:
            break
        verdict = _code_verdict(frame.f_code)
        if verdict is not _SKIP:
            return verdict  # type: ignore[return-value]
        frame = frame.f_back
    return "?"


def _unwrap(fn: Callable, args: Tuple) -> Callable:
    """The callable a job really runs, through ``partial`` and ``Context.run``."""
    for _ in range(8):
        if isinstance(fn, functools.partial):
            fn, args = fn.func, fn.args
            continue
        owner = getattr(fn, "__self__", None)
        if isinstance(owner, contextvars.Context) and args:
            fn, args = args[0], args[1:]
            continue
        break
    return fn


def target_name(fn: Callable, args: Tuple = ()) -> str:
    """``module.qualname`` of the callable a job runs; a lambda gets ``:line``."""
    fn = _unwrap(fn, args)
    func = getattr(fn, "__func__", fn)
    qualname = getattr(func, "__qualname__", None) or type(func).__qualname__
    module = getattr(func, "__module__", None)
    if module is None and getattr(fn, "__self__", None) is not None:
        module = type(fn.__self__).__module__
    name = f"{_short_module(module)}.{qualname}"
    if "<lambda>" in qualname:
        code = getattr(func, "__code__", None)
        if code is not None:
            name += f":{code.co_firstlineno}"
    return name


class RequestWork:
    """Pool seconds one HTTP request caused: run, queue wait, job count.

    Jobs of one request can finish on several workers at once, hence the lock.
    """

    __slots__ = ("_lock", "run_s", "queue_s", "jobs")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.run_s = 0.0
        self.queue_s = 0.0
        self.jobs = 0

    def add(self, run_s: float, queue_s: float) -> None:
        with self._lock:
            self.run_s += run_s
            self.queue_s += queue_s
            self.jobs += 1

    def totals(self) -> Tuple[float, float, int]:
        with self._lock:
            return self.run_s, self.queue_s, self.jobs


class _Row:
    __slots__ = ("calls", "errors", "cpu", "wall", "wait", "max_wall")

    def __init__(self) -> None:
        self.calls = 0
        self.errors = 0
        self.cpu = 0.0
        self.wall = 0.0
        self.wait = 0.0
        self.max_wall = 0.0

    def as_tuple(self) -> Tuple[int, int, float, float, float, float]:
        return (self.calls, self.errors, self.cpu, self.wall, self.wait, self.max_wall)


def read_job_cpu(ident: int) -> Optional[float]:
    """CPU seconds of the thread ``ident`` (``threading.get_ident()``), read from
    any thread: the clock ``time.thread_time()`` reads on that thread. None
    when the platform has no per-thread clock. Only for a live thread: the
    meter reads a job's thread under its lock, which that thread must take
    to leave ``run``."""
    try:
        return time.clock_gettime(time.pthread_getcpuclockid(ident))
    except (AttributeError, OSError, OverflowError):
        return None


class _Job:
    """One running job: its row, its start and the CPU already put in the row."""

    __slots__ = ("start", "key", "cpu0", "credited")

    def __init__(self, start: float, key: Tuple[str, str], cpu0: Optional[float]) -> None:
        self.start = start
        self.key = key
        self.cpu0 = cpu0  # None: no cross-thread clock, counted at the end only
        self.credited = 0.0


def read_thread_cpu(native_id: int) -> Optional[float]:
    """utime+stime seconds of one thread of this process, None when unreadable."""
    from .loop_occupancy import parse_loop_cpu

    try:
        with open(f"/proc/self/task/{native_id}/stat", "r") as fh:
            return parse_loop_cpu(fh.read())
    except OSError:
        return None


class ExecutorMeter:
    """The rows of one pool, cumulative since the meter was made."""

    def __init__(self, name: str, *,
                 thread_cpu: Callable[[int], Optional[float]] = read_thread_cpu,
                 job_cpu: Callable[[int], Optional[float]] = read_job_cpu,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._rows: Dict[Tuple[str, str], _Row] = {}
        self._thread_cpu = thread_cpu
        self._job_cpu = job_cpu
        self._clock = clock
        self.started_at = time.time()
        self._started = clock()
        self._threads: Callable[[], Iterable[threading.Thread]] = lambda: ()
        self._window: Optional[dict] = None
        self._last_window: Optional[dict] = None
        # Jobs running now, by worker thread (a worker runs one job at a time).
        # Each read of the rows puts their CPU so far in their rows.
        self._in_flight: Dict[int, _Job] = {}
        # The longest queue wait of one job: since the meter was made, and
        # since the last window (claunch-lrt95.6). The sums in the rows say
        # how much a pool queued, not whether one job waited long.
        self._max_wait = 0.0
        self._window_max_wait = 0.0

    # -- recording ------------------------------------------------------
    def _row(self, key: Tuple[str, str]) -> _Row:
        row = self._rows.get(key)
        if row is None:
            row = self._rows[key] = _Row()
        return row

    def record(self, target: str, via: str, cpu: float, wall: float,
               wait: float, error: bool) -> None:
        with self._lock:
            self._record(self._row((target, via)), cpu, wall, wait, error)

    def _record(self, row: _Row, cpu: float, wall: float, wait: float, error: bool) -> None:
        row.calls += 1
        row.errors += error
        row.cpu += cpu
        row.wall += wall
        row.wait += wait
        if wall > row.max_wall:
            row.max_wall = wall
        if wait > self._max_wait:
            self._max_wait = wait
        if wait > self._window_max_wait:
            self._window_max_wait = wait

    def run(self, fn: Callable, args: Tuple, kwargs: dict, via: str, queued: float,
            work: Optional[RequestWork] = None):
        """Run one job on the worker thread and record it (and on ``work``, if given)."""
        w0 = time.perf_counter()
        me = threading.get_ident()
        job = _Job(w0, (target_name(fn, args), via), self._job_cpu(me))
        c0 = time.thread_time()
        with self._lock:
            self._in_flight[me] = job
        error = True
        try:
            result = fn(*args, **kwargs)
            error = False
            return result
        finally:
            w1 = time.perf_counter()
            with self._lock:
                # Under the lock, so no read of the rows credits this job
                # between its last clock read and its removal.
                if job.cpu0 is None:
                    cpu = time.thread_time() - c0
                else:
                    c1 = self._job_cpu(me)
                    cpu = job.credited if c1 is None else c1 - job.cpu0
                self._in_flight.pop(me, None)
                self._record(self._row(job.key), cpu - job.credited, w1 - w0,
                             w0 - queued, error)
            if work is not None:
                work.add(w1 - w0, w0 - queued)

    # -- reading --------------------------------------------------------
    def pool_thread_cpu(self) -> Optional[float]:
        """CPU seconds of this pool's live threads, None when none can be read.

        A ``ThreadPoolExecutor`` keeps its workers until shutdown, so the live
        threads are every thread the pool ever ran a job on.
        """
        threads = None
        for _ in range(3):
            try:
                threads = list(self._threads())
                break
            except RuntimeError:  # the pool grew while its thread set was read
                continue
        if threads is None:
            return None
        total = 0.0
        seen = False
        for t in threads:
            tid = getattr(t, "native_id", None)
            cpu = None if tid is None else self._thread_cpu(tid)
            if cpu is not None:
                total += cpu
                seen = True
        return total if seen else None

    def _credit_in_flight(self) -> None:
        """Put each running job's CPU since the last read in its row (lock held)."""
        for ident, job in self._in_flight.items():
            if job.cpu0 is None:
                continue
            now = self._job_cpu(ident)
            if now is None:
                continue
            spent = now - job.cpu0 - job.credited
            if spent > 0.0:
                self._row(job.key).cpu += spent
                job.credited += spent

    def _counts(self) -> Tuple[Dict[Tuple[str, str], Tuple], dict]:
        with self._lock:
            self._credit_in_flight()
            rows = {k: r.as_tuple() for k, r in self._rows.items()}
            jobs = [(j.start, j.key) for j in self._in_flight.values()]
        at = time.perf_counter()
        jobs.sort()
        return rows, {
            "in_flight": len(jobs),
            "oldest_in_flight_s": round(at - jobs[0][0], 3) if jobs else None,
            "in_flight_jobs": [{"target": t, "via": v, "elapsed_s": round(at - start, 3)}
                               for start, (t, v) in jobs],
        }

    def _state(self) -> dict:
        rows, flight = self._counts()
        return {"at": self._clock(), "wall_at": time.time(), "rows": rows,
                "flight": flight, "pool_cpu": self.pool_thread_cpu()}

    def summary(self, limit: Optional[int] = None) -> dict:
        """Cumulative rows since the meter was made."""
        now = self._state()
        with self._lock:
            max_wait = self._max_wait
        return _describe(now["rows"], now["pool_cpu"], self.started_at,
                         now["at"] - self._started, limit, now["flight"], "max_wall_s",
                         max_wait)

    def take_window(self, limit: Optional[int] = None) -> dict:
        """Rows since the previous call (or since the meter was made)."""
        now = self._state()
        prev = self._window
        if prev is None:
            prev = {"at": self._started, "wall_at": self.started_at,
                    "rows": {}, "pool_cpu": 0.0}
        rows = {}
        for key, cur in now["rows"].items():
            old = prev["rows"].get(key)
            if old is None:
                rows[key] = cur
            elif cur[0] != old[0] or cur[2] != old[2]:
                rows[key] = (cur[0] - old[0], cur[1] - old[1], cur[2] - old[2],
                             cur[3] - old[3], cur[4] - old[4], cur[5])
        pool_cpu = (None if now["pool_cpu"] is None or prev["pool_cpu"] is None
                    else now["pool_cpu"] - prev["pool_cpu"])
        self._window = now
        with self._lock:
            max_wait, self._window_max_wait = self._window_max_wait, 0.0
        # The longest single job is not a difference of two snapshots, so a
        # window row carries the maximum since the meter was made, named so.
        window = _describe(rows, pool_cpu, prev["wall_at"], now["at"] - prev["at"], limit,
                           now["flight"], "max_wall_s_since_start", max_wait)
        self._last_window = window
        return window

    def last_window(self) -> Optional[dict]:
        return self._last_window


def _describe(rows: Dict[Tuple[str, str], Tuple], pool_cpu: Optional[float],
              started_at: float, window_s: float, limit: Optional[int],
              flight: dict, max_key: str, max_wait: float = 0.0) -> dict:
    ordered = sorted(rows.items(), key=lambda kv: kv[1][2], reverse=True)
    attributed = sum(v[2] for _, v in ordered)
    shown = ordered if limit is None else ordered[:limit]
    return {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started_at)),
        "window_s": round(window_s, 1),
        "calls": sum(v[0] for _, v in ordered),
        "attributed_cpu_s": round(attributed, 3),
        "pool_thread_cpu_s": None if pool_cpu is None else round(pool_cpu, 3),
        # Not capped at 1: a job whose CPU cannot be read while it runs is
        # counted when it ends, and the two CPU readings are not taken at the
        # same instant.
        "coverage_of_pool_threads": (
            None if not pool_cpu else round(attributed / pool_cpu, 3)),
        "in_flight": flight["in_flight"],
        "oldest_in_flight_s": flight["oldest_in_flight_s"],
        # The running jobs, oldest first; their CPU so far is in their rows.
        "in_flight_jobs": flight["in_flight_jobs"],
        # The longest one job waited in the queue, over the same span.
        "max_wait_s": round(max_wait, 4),
        "rows": [
            {"target": t, "via": v, "calls": c, "errors": e,
             "cpu_s": round(cpu, 4), "wall_s": round(wall, 4),
             "wait_s": round(wait, 4), max_key: round(mx, 4)}
            for (t, v), (c, e, cpu, wall, wait, mx) in shown
        ],
        "rows_total": len(ordered),
    }


class MeteredThreadPoolExecutor(ThreadPoolExecutor):
    """A ``ThreadPoolExecutor`` whose every job is recorded on ``meter``."""

    def __init__(self, *args: Any, meter: ExecutorMeter, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.meter = meter
        meter._threads = lambda: tuple(self._threads)

    def submit(self, fn, /, *args, **kwargs):
        via = caller_site()
        queued = time.perf_counter()
        return super().submit(self.meter.run, fn, args, kwargs, via, queued,
                              REQUEST_WORK.get())


#: The meters of the pools in force, by pool name. ``pools.install`` fills it.
_METERS: Dict[str, ExecutorMeter] = {}


def make_pool(name: str, max_workers: int, *, enabled: Optional[bool] = None) -> ThreadPoolExecutor:
    """A pool named ``name``: metered and registered unless the meter is off."""
    if enabled is None:
        enabled = enabled_from_env()
    if not enabled:
        _METERS.pop(name, None)
        return ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=name)
    meter = ExecutorMeter(name)
    _METERS[name] = meter
    return MeteredThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=name,
                                     meter=meter)


def meters() -> Dict[str, ExecutorMeter]:
    return dict(_METERS)


NOTE = ("coverage_of_pool_threads = attributed_cpu_s / pool_thread_cpu_s, where the "
        "denominator is the CPU of that pool's own threads only (interactive / "
        "background), not of the process. A running job's CPU so far is put in its "
        "row at every read (snapshot or log window) and the rest when it ends, so "
        "the windows a job spans sum to its CPU; a row with calls 0 is a job still "
        "running. in_flight_jobs lists the running jobs (target, via, elapsed_s). "
        "Where a thread's CPU clock cannot be read from another thread a job is "
        "counted when it ends and one window can read above 1. To judge attribution over a "
        "span, take two snapshots of this endpoint that far apart and divide the "
        "difference of attributed_cpu_s by the difference of pool_thread_cpu_s, "
        "noting in_flight at both ends")


def snapshot(limit: Optional[int] = 50) -> dict:
    """What ``GET /api/daemon/executor`` answers: cumulative rows and the last log window."""
    ms = meters()
    return {
        "enabled": bool(ms),
        "note": NOTE,
        "pools": {name: m.summary(limit) for name, m in ms.items()},
        "last_window": {name: m.last_window() for name, m in ms.items()},
    }


def take_windows(limit: Optional[int] = None) -> Optional[dict]:
    """Every pool's rows since the previous call; None when nothing is metered."""
    ms = meters()
    if not ms:
        return None
    return {name: m.take_window(limit) for name, m in ms.items()}


def window_lines(windows: Optional[dict], rows: int = LOG_ROWS) -> List[str]:
    """Log lines for :func:`take_windows`'s answer, beside the loop occupancy rows."""
    if not windows:
        return []
    lines: List[str] = []
    for name, w in windows.items():
        pool_cpu = w["pool_thread_cpu_s"]
        cov = w["coverage_of_pool_threads"]
        lines.append(
            "executor %s: calls=%d attributed_cpu=%.2fs pool_thread_cpu=%s coverage=%s "
            "in_flight=%d max_wait=%.2fs (share of the %s pool's own threads, not the "
            "process; running jobs counted so far)" % (
                name, w["calls"], w["attributed_cpu_s"],
                "?" if pool_cpu is None else "%.2fs" % pool_cpu,
                "?" if cov is None else "%.1f%%" % (100.0 * cov), w["in_flight"],
                w.get("max_wait_s", 0.0), name))
        for r in w["rows"][:rows]:
            lines.append("  %.2fs cpu %.2fs wall %5d calls  %s  via %s" % (
                r["cpu_s"], r["wall_s"], r["calls"], r["target"], r["via"]))
    return lines
