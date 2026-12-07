"""Two thread pools for the work the daemon moves off its event loop (claunch-d18v8).

Every ``asyncio.to_thread`` in the daemon used to land on the loop's one
default executor. A request handler that waits on a file read and a clock that
walks every worktree for several seconds then queued behind each other: when
all workers were busy with the clock's scans, a dashboard request found no
free worker. On a GIL build that was masked by the GIL itself, since only one
of those threads ran Python at a time anyway. On a free-threaded build the
threads run in parallel, so the same pile-up shows up as CPU contention with
the event loop thread, and the split below matters.

* ``interactive`` -- the loop's default executor. Short work a request or a
  terminal is waiting on. ``to_thread`` keeps using it.
* ``background`` -- clocks, sweeps, cleanup and scans that run for seconds and
  are not on any caller's critical path. Capped well below the core count so
  they cannot take every core from the loop thread and the interactive pool.

Sizes come from ``daemon.thread_pool_interactive`` / ``thread_pool_background``
(0 = derive from the core count).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import os
import sys
import sysconfig
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional, TypeVar

from . import executor_meter

T = TypeVar("T")

_background: Optional[ThreadPoolExecutor] = None

#: The session list's one assembly thread (claunch-0ephi.10), metered under its
#: own name once :func:`install` ran (claunch-lrt95.4); see :func:`sessions_assemble`.
_sessions_assemble: Optional[ThreadPoolExecutor] = None
_sessions_assemble_lock = threading.Lock()
_cflow2_start: Optional[ThreadPoolExecutor] = None
_cflow2_start_lock = threading.Lock()
_cflow_watch_store: Optional[ThreadPoolExecutor] = None
_cflow_watch_store_lock = threading.Lock()
_loops_ledger: Optional[ThreadPoolExecutor] = None
_loops_ledger_lock = threading.Lock()


def gil_state() -> dict:
    """Which interpreter build this daemon runs on and whether its GIL is on.

    ``build`` is ``free-threaded`` for a 3.14t interpreter and ``gil`` for the
    regular one. ``gil`` is the live state: a free-threaded build turns it back
    on when it imports an extension that does not declare itself safe without
    it (zvec's ``_zvec``), unless ``PYTHON_GIL=0`` is set. ``reenabled`` is that
    case, a free-threaded build that is running with the GIL on.
    """
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    enabled = bool(sys._is_gil_enabled()) if hasattr(sys, "_is_gil_enabled") else True
    return {
        "build": "free-threaded" if free_threaded else "gil",
        "gil": enabled,
        "reenabled": free_threaded and enabled,
        "python": ".".join(str(p) for p in sys.version_info[:3]),
    }


#: The GIL switch interval a daemon with the GIL on runs at (seconds), unless
#: ``daemon.gil_switch_interval`` says otherwise (0 = keep Python's 0.005).
#:
#: Measured for claunch-6oxg6 (C), 3.14.7 GIL build: every call that releases
#: the GIL (a stat, a sqlite step, a socket read) has to take it back, and with
#: CPU-bound threads running (screen rendering) that waits up to the switch
#: interval. 800 isfile+islink calls on the loop thread took 2.0 ms alone,
#: 2.7 s beside 2 busy threads and 13.5 s beside 8; the loop's 10 ms ticker
#: woke up to 15.8 s late. The free-threaded build measured 2.0-3.3 ms in the
#: same runs. With the calls moved off the loop and 8 busy threads, the
#: ticker's worst lateness was 786 ms at 0.005, 96 ms at 0.001 and 25 ms at
#: 0.0002; the busy threads' throughput was within the noise at 0.001 and
#: 25-40 % lower at 0.0002. Hence 0.001.
GIL_SWITCH_INTERVAL = 0.001


def tune_gil(cfg: dict) -> dict:
    """Shorten the GIL switch interval when this daemon runs with the GIL on.

    A free-threaded build with the GIL off is left alone (the interval does not
    apply); one an extension turned the GIL back on is tuned like a GIL build.
    Returns what was applied, for the start-up log line."""
    state = gil_state()
    before = sys.getswitchinterval()
    if not state["gil"]:
        return {"gil": False, "switchinterval": before, "changed": False}
    try:
        wanted = float(cfg.get("gil_switch_interval", GIL_SWITCH_INTERVAL))
    except (TypeError, ValueError):
        wanted = GIL_SWITCH_INTERVAL
    if wanted <= 0:
        return {"gil": True, "switchinterval": before, "changed": False}
    sys.setswitchinterval(wanted)
    return {"gil": True, "switchinterval": sys.getswitchinterval(), "changed": True,
            "was": before}


def interactive_size(configured: int = 0) -> int:
    """Workers for the interactive pool: ``configured``, else cores + 4 up to 32.

    That is what asyncio picks for its default executor; it is spelled out here
    so the setting and the log line state the number in force.
    """
    if configured and configured > 0:
        return int(configured)
    return min(32, (os.cpu_count() or 1) + 4)


def background_size(configured: int = 0) -> int:
    """Workers for the background pool: ``configured``, else a quarter of the cores, 2..8."""
    if configured and configured > 0:
        return int(configured)
    return max(2, min(8, (os.cpu_count() or 1) // 4))


#: The thread name prefix and meter name of :func:`cflow2_start`.
CFLOW2_START = "cflow2-start"
#: Its workers. A start is rare and two on one scope serialize on its slot
#: lock anyway; two keep one start that waits on a peer's lock from holding
#: up a start on another scope.
CFLOW2_START_WORKERS = 2


def cflow2_start() -> ThreadPoolExecutor:
    """The threads a cflow2 run's start runs on (``cflow2_web.start_run_async``).

    Not the background pool: the clocks' scans share that pool, and with all
    of its workers in scans a start waited for the first to end -- 2.8 s in
    a synthetic run with every worker busy, and single scans ran up to 118 s
    (claunch-lrt95.6). Not the interactive pool either, whose queue waits
    summed to 547 s in the same daemon's 17 minutes. :func:`install` makes it
    metered (``/api/daemon/executor``); without it (tests that drive the
    start without ``_serve``) it is a plain pool made on first use.
    """
    global _cflow2_start
    pool = _cflow2_start
    if pool is not None:
        return pool
    with _cflow2_start_lock:
        if _cflow2_start is None:
            _cflow2_start = ThreadPoolExecutor(
                max_workers=CFLOW2_START_WORKERS, thread_name_prefix=CFLOW2_START)
        return _cflow2_start


async def on(pool: ThreadPoolExecutor, func: Callable[..., T], /, *args: Any,
             **kwargs: Any) -> T:
    """``asyncio.to_thread`` on ``pool``, with the caller's context."""
    ctx = contextvars.copy_context()
    call = functools.partial(ctx.run, func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(pool, call)


#: The thread name prefix and meter name of :func:`cflow_watch_store`.
CFLOW_WATCH_STORE = "cflow-watch-store"


def cflow_watch_store() -> ThreadPoolExecutor:
    """The one thread every cflow watch subscription write runs on.

    A watcher's rows live in its ``loops.json`` and every change is a read,
    a change and a write of that file. Run on the loop, a slow disk stalled
    every request; run on a shared pool, a tick's write of rows it read
    before a subscribe landed after it and dropped the new row
    (claunch-lrt95.6.1). One thread runs the changes in the order they were
    asked for, so none of them reads rows another is about to replace.
    :func:`install` makes it metered (``/api/daemon/executor``); without it it
    is a plain one-thread pool made on first use.
    """
    global _cflow_watch_store
    pool = _cflow_watch_store
    if pool is not None:
        return pool
    with _cflow_watch_store_lock:
        if _cflow_watch_store is None:
            _cflow_watch_store = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=CFLOW_WATCH_STORE)
        return _cflow_watch_store


#: The thread name prefix and meter name of :func:`loops_ledger`.
LOOPS_LEDGER = "loops-ledger"


def loops_ledger() -> ThreadPoolExecutor:
    """The one thread the mesh's loop-ledger writes run on (claunch-lrt95.6.1.1).

    A send that bounces for a full inbox records a re-send loop on its
    sender's ``loops.json``, and the next send that lands closes it: a read,
    a change and a write of that file, under the session's doc lock. Run on
    the loop (inside the synchronous ``MeshManager._send_core``) a slow disk,
    or a cflow watch save holding the same lock, stalled every request. One
    thread keeps the writes in the order the sends made them, so a close
    never runs before the add it closes. :func:`install` makes it metered
    (``/api/daemon/executor``); without it it is a plain one-thread pool made
    on first use.
    """
    global _loops_ledger
    pool = _loops_ledger
    if pool is not None:
        return pool
    with _loops_ledger_lock:
        if _loops_ledger is None:
            _loops_ledger = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=LOOPS_LEDGER)
        return _loops_ledger


def install(loop: asyncio.AbstractEventLoop, cfg: dict) -> dict:
    """Size the loop's default executor and create the background pool.

    Returns the sizes in force. Called once from ``_serve``; a second call
    replaces the background pool and leaves the old one to drain.
    """
    global _background, _sessions_assemble, _branch_read
    n_inter = interactive_size(int(cfg.get("thread_pool_interactive") or 0))
    n_back = background_size(int(cfg.get("thread_pool_background") or 0))
    # Both pools count each job's CPU by what ran and who submitted it
    # (claunch-t7d3w, daemon/executor_meter.py); CLAUNCH_EXECUTOR_METER=0 makes
    # them plain ThreadPoolExecutors.
    loop.set_default_executor(executor_meter.make_pool("interactive", n_inter))
    old, _background = _background, executor_meter.make_pool("background", n_back)
    if old is not None:
        old.shutdown(wait=False)
    global _cflow2_start
    with _cflow2_start_lock:
        old, _cflow2_start = (
            _cflow2_start, executor_meter.make_pool(CFLOW2_START, CFLOW2_START_WORKERS))
    if old is not None:
        old.shutdown(wait=False)
    global _cflow_watch_store
    with _cflow_watch_store_lock:
        old, _cflow_watch_store = (
            _cflow_watch_store, executor_meter.make_pool(CFLOW_WATCH_STORE, 1))
    if old is not None:
        old.shutdown(wait=False)
    global _loops_ledger
    with _loops_ledger_lock:
        old, _loops_ledger = (
            _loops_ledger, executor_meter.make_pool(LOOPS_LEDGER, 1))
    if old is not None:
        old.shutdown(wait=False)
    with _sessions_assemble_lock:
        old, _sessions_assemble = (
            _sessions_assemble, executor_meter.make_pool(SESSIONS_ASSEMBLE, 1))
    if old is not None:
        old.shutdown(wait=False)
    with _branch_read_lock:
        old, _branch_read = (
            _branch_read, executor_meter.make_pool(BRANCH_READ, BRANCH_READ_WORKERS))
    if old is not None:
        old.shutdown(wait=False)
    return {"interactive": n_inter, "background": n_back}


#: The thread name prefix and meter name of :func:`sessions_assemble`.
SESSIONS_ASSEMBLE = "sessions-assemble"


def sessions_assemble() -> ThreadPoolExecutor:
    """The one worker thread the session list's assembly runs on.

    Not the default executor: ``GET /api/sessions`` is the daemon's hottest
    read, and a thread of its own keeps its hops in order and out of the pool
    every other request shares (claunch-0ephi.10). :func:`install` makes it a
    metered pool of its own -- still one thread, still its own queue -- so its
    seconds show in ``/api/daemon/executor`` and in a slow request's log line
    (claunch-lrt95.4). Without :func:`install` (tests that drive a handler
    without ``_serve``) it is a plain one-thread pool made on first use.
    """
    global _sessions_assemble
    pool = _sessions_assemble
    if pool is not None:
        return pool
    with _sessions_assemble_lock:
        if _sessions_assemble is None:
            _sessions_assemble = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=SESSIONS_ASSEMBLE)
        return _sessions_assemble


#: The thread name prefix and meter name of :func:`branch_read`.
BRANCH_READ = "branch-read"
BRANCH_READ_WORKERS = 2

_branch_read: Optional[ThreadPoolExecutor] = None
_branch_read_lock = threading.Lock()


def branch_read() -> ThreadPoolExecutor:
    """The two worker threads a session's branch reading runs on (claunch-lrt95.13).

    ``daemon.api._read_branch_later`` reads one ``HEAD`` file per checkout: a
    job of milliseconds. On the interactive pool it queued behind jobs that
    hold a worker for minutes (the cflow2 definition sweep, a RAG index swap,
    a rail read): 718 s of that pool's 906 s queue wait in one 32-minute window
    were branch readings. A pool of its own keeps the reading behind other
    branch readings only. :func:`install` makes it a metered pool, so its wait
    shows in ``/api/daemon/executor`` as ``branch-read``. Without
    :func:`install` (tests that drive a handler without ``_serve``) it is a
    plain pool made on first use.
    """
    global _branch_read
    pool = _branch_read
    if pool is not None:
        return pool
    with _branch_read_lock:
        if _branch_read is None:
            _branch_read = ThreadPoolExecutor(
                max_workers=BRANCH_READ_WORKERS, thread_name_prefix=BRANCH_READ)
        return _branch_read


def shutdown() -> None:
    """Stop accepting background work. Does not join: a worker may be in a subprocess."""
    global _background
    pool, _background = _background, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def submit_background(func: Callable[..., T], /, *args: Any, **kwargs: Any) -> None:
    """Run ``func`` on the background pool without waiting for it.

    For callers that are not coroutines (a boot step, an exit hook). With no
    pool installed (tests that drive a component without ``_serve``) the call
    gets a daemon thread of its own, so callers need no guard.
    """
    pool = _background
    ctx = contextvars.copy_context()
    call = functools.partial(ctx.run, func, *args, **kwargs)
    if pool is None:
        threading.Thread(target=call, name="background-submit", daemon=True).start()
        return
    pool.submit(call)


async def background(func: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """``asyncio.to_thread`` on the background pool.

    Falls back to the default executor when no pool is installed (tests that
    drive a component without ``_serve``), so callers need no guard.
    """
    pool = _background
    if pool is None:
        return await asyncio.to_thread(func, *args, **kwargs)
    ctx = contextvars.copy_context()
    call = functools.partial(ctx.run, func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(pool, call)
