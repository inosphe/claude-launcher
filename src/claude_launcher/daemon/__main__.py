"""Daemon process entrypoint: ``python -m claude_launcher.daemon``.

Started detached by the CLI's auto-start (or ``claunch daemon start``); runs
until ``POST /api/daemon/shutdown`` (or SIGINT when run in the foreground with
``--foreground`` for debugging).
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import contextlib
import faulthandler
import functools
import logging
import logging.handlers
import os
import queue
import signal
import sys
import sysconfig
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from aiohttp import web

from .. import config, daemon_client, providers, routing, session_env, store
from .. import beads_db, beads_service
from . import basetemp_reaper
from . import session_seq
from . import host_watch
from . import child_restart
from . import pr_stamps
from . import cflow2_clock as cflow2_clock_mod
from . import cflow_clock, paths, pools, profiling, restart_notice, resume, runtime_state, window as window_mod
from . import harness as harness_mod
from . import fault_pause, hold as hold_mod, overload_continue, instance_manifest, open_files, operator_keepalive, restore_queue, session_procs, session_reminder
from .api import build_app, close_websockets, notify_shutdown
from . import api as api_mod
from . import bd_serve as bd_serve_mod
from .manager import SessionManager
from .mesh import MeshError, MeshManager

log = logging.getLogger("claunch.daemon")

#: What ``_serve`` returns when the shutdown it drained was a restart request
#: (``POST /api/daemon/restart``): ``main`` spawns the successor only after
#: releasing the singleton lock, so the new daemon finds it free instead of
#: spending its grace window waiting this process out. Never a process exit
#: code — the restarting daemon itself still exits 0.
RESTART_CODE = 75

#: The port a restarting named instance hands its successor (see
#: :func:`_successor_env`). A variable of its own that the successor removes
#: as it starts: handed over as ``CLAUNCH_DAEMON_PORT`` it stayed in the
#: successor's environment, reached every session it launched, and a session's
#: ``claunch -L other`` then auto-started the other instance on this one's
#: port (claunch-d55af).
SUCCESSOR_PORT_ENV = "CLAUNCH_SUCCESSOR_PORT"

#: Exit code of a daemon that refused to start because its home has no
#: config file (:func:`config.missing_config_error`).
NO_CONFIG_EXIT = 3
#: A board reads through the shared Dolt server and that server is not ours
#: (claunch-tma4m). Distinct from NO_CONFIG_EXIT so a service manager and an
#: operator can tell "no configuration" from "the server is missing/foreign",
#: which need different hands: one is a setup step, the other is the
#: supervisor or a squatter on port 3308.
SHARED_SERVER_EXIT = 4


LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"
#: How long the exit waits for the log listener to write what is queued.
LOG_STOP_GRACE = 5.0


class _LogListener(logging.handlers.QueueListener):
    """A listener whose stop gives up after a grace instead of joining forever."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.abandoned = threading.Event()

    def dequeue(self, block: bool):
        # Once abandoned it takes nothing more, so the stopper is the only
        # reader of the queue. The record it is writing when the flag goes up
        # may land after the ones the stopper writes; a thread already blocked
        # inside get() could also take one more. Both are one record.
        if self.abandoned.is_set():
            return self._sentinel
        return super().dequeue(block)

    def stop(self, timeout: Optional[float] = None) -> bool:
        """True when the thread ended within ``timeout``; else it is abandoned."""
        thread = self._thread
        if thread is None:
            return True
        self.enqueue_sentinel()
        thread.join(timeout)
        self._thread = None
        if thread.is_alive():
            self.abandoned.set()
            return False
        return True


# (queue handler, listener, real handlers) while logging goes through the queue.
_log_pipeline = None


def _setup_logging(foreground: bool) -> None:
    """Send every record to one queue; a listener thread writes the file/stderr.

    The event loop thread only enqueues. A synchronous ``FileHandler.emit`` on
    it stopped every request for as long as the disk took (claunch-0ephi.5:
    ``flush`` 8.6 s inside ``mesh._sync_guest_once``). One queue keeps the
    lines in call order across levels; ``StreamHandler.emit`` flushes after
    each record, so a WARNING or above is in the file right after the listener
    handles it. ``_stop_logging`` drains the queue at exit.
    """
    global _log_pipeline
    _stop_logging()
    handlers = [logging.StreamHandler(sys.stderr)]
    try:
        paths.daemon_dir().mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(paths.log_file(), encoding="utf-8"))
    except OSError:
        pass
    real = handlers if foreground else handlers[1:] or handlers
    formatter = logging.Formatter(LOG_FORMAT)
    for handler in real:
        handler.setFormatter(formatter)
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.setLevel(logging.INFO)
    log_queue = queue.Queue()
    queue_handler = logging.handlers.QueueHandler(log_queue)
    listener = _LogListener(log_queue, *real, respect_handler_level=False)
    root.addHandler(queue_handler)
    listener.start()
    _log_pipeline = (queue_handler, listener, real)


def _stop_logging(grace: float = LOG_STOP_GRACE) -> None:
    """Write what is queued, then log straight to the handlers again.

    Safe to call twice and before ``_setup_logging``. Records logged after it
    (the exit path) are written synchronously: nothing is serving by then.
    """
    global _log_pipeline
    pipeline, _log_pipeline = _log_pipeline, None
    if pipeline is None:
        return
    queue_handler, listener, real = pipeline
    if not listener.stop(grace):
        _drain_abandoned(queue_handler.queue, real)
    root = logging.getLogger()
    root.removeHandler(queue_handler)
    for handler in real:
        root.addHandler(handler)


def _drain_abandoned(log_queue: "queue.Queue", real: list, lock_wait: float = 1.0) -> None:
    """Write what the abandoned listener left in the queue, in queue order.

    The listener is stuck, so the stopper is the only reader now. A handler
    whose lock the listener still holds (it is inside that handler's write) is
    not waited for past ``lock_wait``: its records are counted and reported on
    stderr instead, so the exit stays bounded.
    """
    pending = []
    while True:
        try:
            record = log_queue.get_nowait()
        except queue.Empty:
            break
        if isinstance(record, logging.LogRecord):
            pending.append(record)
    for handler in real:
        lock = getattr(handler, "lock", None)
        if lock is not None and not lock.acquire(timeout=lock_wait):
            if pending:
                with contextlib.suppress(Exception):
                    sys.stderr.write(f"log: {len(pending)} record(s) dropped, the log "
                                     f"writer is stuck ({handler!r})\n")
            continue
        try:
            for record in pending:
                handler.handle(record)
        finally:
            if lock is not None:
                lock.release()


atexit.register(_stop_logging)


# Kept open for the life of the process: faulthandler writes to its file
# descriptor from the signal handler, so the file object must not be collected.
_stack_dump_file = None
#: What _register_stack_dump could not do, for main() to log once logging is up.
_stack_dump_problem = ""
_PREV_USR1 = None


def _shutdown_who(app) -> str:
    """Who asked for this shutdown and which restart hold stood
    (claunch-uvm1o.1). Best effort: a log line must not stop a shutdown."""
    try:
        from .restart_hold import status as hold_status
        from .restart_notice import describe_shutdown

        try:
            hold = hold_status()
        except Exception:  # noqa: BLE001 -- an unreadable hold is no hold
            hold = None
        return describe_shutdown(app.get("shutdown_caller"), hold)
    except Exception as exc:  # noqa: BLE001
        return f"caller=unreadable ({exc})"


def stack_dump_path() -> Path:
    return paths.daemon_dir() / "stacks.log"


def format_all_stacks() -> str:
    """Every thread's Python stack, the main thread first, with no thread cap.

    ``faulthandler`` stops at 100 threads and lists the newest first, so on a
    daemon with ~200 threads the main thread (the event loop) was missing
    (claunch-0ephi.5, 40 dumps on 2026-11-26).
    """
    names = {t.ident: t.name for t in threading.enumerate()}
    main = threading.main_thread().ident
    frames = sys._current_frames()
    order = sorted(frames, key=lambda ident: (ident != main, ident))
    out = [f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} pid {os.getpid()}: {len(frames)} thread(s) ---\n"]
    for ident in order:
        label = "MainThread " if ident == main else ""
        out.append(f"\nThread 0x{ident:x} {label}({names.get(ident, '?')}):\n")
        out.extend(traceback.format_stack(frames[ident]))
    return "".join(out)


def _write_all_stacks(_signum=None, _frame=None) -> None:
    """Python-level SIGUSR1 handler: the whole dump, once the main thread runs Python."""
    try:
        text = format_all_stacks()
        with open(stack_dump_path(), "a", encoding="utf-8") as handle:
            handle.write(text)
    except Exception:  # noqa: BLE001 -- a dump must not end the daemon
        log.warning("SIGUSR1 stack dump failed", exc_info=True)


def _register_stack_dump() -> Optional[Path]:
    """Append stacks to ``<daemon dir>/stacks.log`` on SIGUSR1 (claunch-2ybw3.14,
    claunch-0ephi.5).

    Two writers, both off a plain signal delivery (no signal mask, so child
    processes keep SIGUSR1 unblocked):

    * ``faulthandler`` (C level, works while the event loop is stuck in a
      call) dumps the thread that receives the signal. Linux hands a
      process-directed signal to the main thread first, so this is the main
      thread's stack. ``all_threads=True`` is not used: it stops at 100
      threads, lists the newest first and so lost the main thread on a daemon
      with ~200 threads.
    * ``chain=True`` then runs the Python handler, which writes every thread
      (main first, no cap) as soon as the main thread executes Python again.
      Limit: while the main thread sits in a C-level call that does not
      return (a blocking file write, a subprocess wait, sqlite), only its own
      stack is written; the other threads follow when it returns, and never
      if it never returns.

    The Python handler needs the main thread to install; elsewhere (tests that
    run ``main`` in a worker) only the faulthandler part is set up. No-op
    where the platform has no SIGUSR1 (Windows).
    """
    global _stack_dump_file, _stack_dump_problem, _PREV_USR1
    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:
        return None
    path = stack_dump_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")
        if threading.current_thread() is threading.main_thread():
            _PREV_USR1 = signal.signal(sig, _write_all_stacks)
        faulthandler.register(sig, file=handle, all_threads=False, chain=True)
    except (OSError, RuntimeError, ValueError) as exc:
        _stack_dump_problem = f"could not register the SIGUSR1 stack dump ({exc})"
        return None
    if _stack_dump_file is not None and _stack_dump_file is not handle:
        with contextlib.suppress(OSError):
            _stack_dump_file.close()
    _stack_dump_file = handle
    return path


def _unregister_stack_dump() -> None:
    """Undo ``_register_stack_dump`` (tests)."""
    global _stack_dump_file, _PREV_USR1
    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:
        return
    with contextlib.suppress(Exception):
        faulthandler.unregister(sig)
    if _PREV_USR1 is not None and threading.current_thread() is threading.main_thread():
        signal.signal(sig, _PREV_USR1)
    _PREV_USR1 = None
    if _stack_dump_file is not None:
        with contextlib.suppress(OSError):
            _stack_dump_file.close()
        _stack_dump_file = None


def _quiet_reset_errors(loop: asyncio.AbstractEventLoop) -> None:
    """Stop a peer's abrupt disconnect from logging as a daemon error.

    On Windows the proactor closes a socket by calling ``shutdown()`` on it
    from a callback; when the far end already sent a reset (WinError 10054 —
    a closed browser tab, a killed ``claunch attach``) that call raises inside
    asyncio itself, with no coroutine to receive it, and the default handler
    reports it at ERROR. Nothing is wrong and nothing can be done about it
    from here — the connection is over either way — so a connection reset with
    no task behind it is demoted to debug and everything else keeps the
    default handling.
    """
    default = loop.get_exception_handler()

    def handler(loop_: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        if isinstance(exc, ConnectionResetError) and context.get("future") is None:
            log.debug("connection reset by peer: %s", context.get("message"))
            return
        if default is None:
            loop_.default_exception_handler(context)
        else:
            default(loop_, context)

    loop.set_exception_handler(handler)


#: Seconds a starting daemon waits for a PTY host still held by its
#: predecessor's connection (see :func:`_connect_pty_host`).
HOST_BUSY_WAIT = 15.0


def _connect_pty_host(cfg: dict):
    """The PTY host client when ``pty_host`` is on (claunch-xnnct), else None.

    Installed before the first spawn (restore_all). A host that cannot be
    reached is logged and the daemon spawns its sessions itself, as it does
    with the setting off: the setting must not be a way to start no sessions.
    """
    from . import host_code

    host_code.configure(bool(cfg.get("pty_host")) and sys.platform != "win32")
    if not cfg.get("pty_host"):
        _end_leftover_pty_host()
        return None
    if sys.platform == "win32":
        log.warning("pty_host is set but the PTY host runs on POSIX only; spawning in the daemon")
        return None
    from . import pty_backend
    from .ptyhost import client as ptyhost_client

    directory = paths.ptyhost_dir()
    deadline = time.monotonic() + HOST_BUSY_WAIT
    signalled = False
    while True:
        try:
            client = ptyhost_client.ensure_host(directory)
            break
        except Exception as exc:
            busy = "busy" in str(exc)
            # One client at a time: a predecessor that has not let go yet
            # holds the connection for a moment. Starting without the host
            # would relaunch every session it still runs (claunch-xnnct.1).
            if busy and time.monotonic() < deadline:
                time.sleep(0.2)
                continue
            # A live host that refused us (another protocol version, a token
            # that no longer matches) still runs its sessions. It is ended
            # by signal and a fresh one started, so the records relaunch
            # once; a busy one is somebody's, and is left alone.
            if not busy and not signalled and ptyhost_client.host_alive(directory) is not None:
                signalled = True
                if ptyhost_client.stop_refusing_host(directory):
                    continue
            stranded = ptyhost_client.host_alive(directory)
            if stranded is not None:
                pty_backend.mark_stranded(stranded)
                log.error(
                    "pty_host is set but PTY host pid %s could not be used or ended (%s); "
                    "the sessions it runs are not relaunched, and new ones spawn in the daemon",
                    stranded, exc,
                )
            else:
                log.error("pty_host is set but no PTY host could be reached (%s); "
                          "spawning in the daemon", exc)
            return None
    pty_backend.use_host(client)
    log.info("sessions run in PTY host pid %s (code %s)", client.host_pid, client.host_code)
    state = host_code.info()
    if state["stale"]:
        # Same protocol, other bytes: the host kept running across a keep
        # restart that changed its files (claunch-xnnct.3). It works; it
        # just runs the old code until a restart with --with-pty-host.
        log.warning(
            "PTY host pid %s runs code %s and this daemon loaded %s; it keeps "
            "running the older code until 'claunch daemon restart --with-pty-host'",
            client.host_pid, client.host_code or "(none reported)", state["daemon_code"],
        )
    return client


def _end_leftover_pty_host() -> None:
    """With ``pty_host`` off, end a host a previous daemon left running.

    A restart that kept sessions leaves the host running; when the setting
    was turned off in between, nothing would adopt them. They are ended here,
    before restore_all, which then relaunches each from its record (the
    ``--resume`` path) as it does for any session that ended across a restart.
    """
    if sys.platform == "win32":
        return
    from .ptyhost import client as ptyhost_client

    from . import pty_backend

    directory = paths.ptyhost_dir()
    if ptyhost_client.host_alive(directory) is None:
        return
    try:
        client = ptyhost_client.HostClient.connect(directory)
    except Exception as exc:
        log.warning("pty_host is off and a PTY host is still running, but it "
                    "could not be reached to end it (%s); ending it by signal", exc)
        client = None
    if client is not None:
        try:
            count = len(client.list())
            log.warning("pty_host is off: ending the PTY host a previous daemon left "
                        "running and its %d session(s); they are restored from their "
                        "records", count)
            client.end_all()
            client.shutdown_host()
            return
        except Exception:
            log.warning("could not end the leftover PTY host", exc_info=True)
            client.close()
    # Its sessions are relaunched from their records next; while the host
    # still runs them, that would run each conversation twice.
    if not ptyhost_client.stop_refusing_host(directory):
        pid = ptyhost_client.host_alive(directory)
        pty_backend.mark_stranded(pid)
        log.error("pty_host is off and PTY host pid %s could not be ended; the "
                  "sessions it runs are not relaunched", pid)


def _close_pty_host(client, mode: str) -> None:
    """Let go of the PTY host at teardown: leave it running ("keep") or shut
    it down with whatever it still holds ("full", "stop")."""
    if mode == "keep":
        client.close()
        return
    try:
        client.shutdown_host()
    except Exception:
        log.warning("the PTY host did not confirm its shutdown", exc_info=True)
        client.close()


def _build_session_manager(cfg: dict) -> SessionManager:
    """The daemon's :class:`SessionManager`, built from the saved daemon config.

    One function so the start-up path and the save-then-start round trip in
    ``tests/test_background_render_setting.py`` build the manager the same way.
    """
    # Whether a session's tree can be held under an operating-system memory
    # limit is probed now, off this thread, so the first start finds the
    # answer (daemon.session_memory_hard_limit_mb).
    from . import memory_limit

    memory_limit.warm()
    return SessionManager(
        idle_threshold=float(cfg["idle_threshold"]),
        scrollback=int(cfg["scrollback_lines"]),
        restore_default=bool(cfg["restore"]),
        focused_session_scheduling=bool(cfg["focused_session_scheduling"]),
        background_render_delay=float(cfg["background_render_delay"]),
        background_render_budget=float(cfg["background_render_budget_kib"]) * 1024,
        restore_stagger=float(cfg.get("restore_stagger_seconds") or 0.0),
    )


def _wire_cflow2_hooks(mesh_manager, cflow2_clock) -> None:
    """Connect the cflow v2 engine to the mesh's deliveries and its record.

    Two directions, both silent when they go missing -- the run simply never
    wakes and nothing logs:

    * a mesh block typed into a driver may end its ``wait.wake`` wait
      (claunch-az237.16), through ``delivered_hooks``;
    * a wait entered after its answer arrived reads the message record back
      (claunch-gbja0), through :data:`claude_launcher.cflow2.runtime.
      WAKE_HISTORY_FN`.

    Kept in one function so a test can see both wired; ``_serve`` calls it
    where the v2 clock starts.
    """
    from ..cflow2 import runtime as cflow2_runtime

    mesh_manager.delivered_hooks.append(cflow2_clock.mesh_delivered)
    cflow2_runtime.WAKE_HISTORY_FN = mesh_manager.wake_history


def _operator_keepalive(manager, app, mesh_manager) -> None:
    """Grant keep-alive to operator sessions that have not been granted yet.

    This is the daemon's one pre-pass (claunch-higqx, claunch-rbl1f): it runs
    once at start, for the sessions restore brought back, and again at the top
    of every idle-hold pass (:class:`hold.HoldClock`'s ``before`` hook), which
    is what catches a mesh ``operator`` role given after the session was
    created. The grant itself happens once per session -- see
    :mod:`operator_keepalive` -- so a flag the user cleared stays cleared.

    It is module-level, and ``_serve`` binds it with its arguments, so a test
    drives the same function the daemon's boot and clock drive rather than a
    copy of it.
    """
    operator_keepalive.ensure(
        manager, operators=app.get("operators_v2"), mesh_mgr=mesh_manager
    )


def _start_serve_idle_clock(app):
    """Start the idle clock for the app's ``ServeManager``; ``None`` without one."""
    serve_manager = app.get("bd_serve")
    if serve_manager is None:
        return None
    clock = bd_serve_mod.IdleClock(serve_manager)
    clock.start()
    return clock


async def _serve(
    host: str, port: int, cfg: dict, bound: Optional[dict] = None,
    plan: Optional[dict] = None,
) -> int:
    _quiet_reset_errors(asyncio.get_running_loop())
    pool_sizes = pools.install(asyncio.get_running_loop(), cfg)
    log.info("thread pools: %s", pool_sizes)
    log.info("GIL switch interval: %s", pools.tune_gil(cfg))
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        # A free-threaded build turns the GIL back on when it imports an
        # extension that does not declare itself safe without it (zvec's
        # _zvec, as of 0.8.x). The daemon then runs, but with none of the
        # parallelism the build is chosen for.
        if sys._is_gil_enabled():
            log.warning(
                "free-threaded Python, but the GIL is on (an extension re-enabled it); "
                "set PYTHON_GIL=0 to keep it off"
            )
        else:
            log.info("free-threaded Python, GIL off")
    pty_host = _connect_pty_host(cfg)
    manager = _build_session_manager(cfg)
    # The child-name index reads every session directory once; built off the
    # loop so the first /api/sessions/check finds it ready (claunch-lrt95.16).
    asyncio.get_running_loop().run_in_executor(None, session_seq.warm)
    # Said now, before the window manager or any handler can ask about a
    # session: until the restore below has run, a name this manager does not
    # know is a session still coming back (claunch-qzomq).
    manager.expect_restore()
    # The fleet is restored *after* the port is bound (see below). Until
    # claunch-9akgh it ran here, and every client spent its whole duration
    # looking at a daemon that answered nothing -- measured on 2026-10-21 as
    # 11.7s of a 19.6s keep restart, all of it before the first byte of the
    # successor's HTTP surface existed.
    mesh_manager = MeshManager(manager)
    mesh_manager.load_all()

    token = runtime_state.load_or_create_token()
    relay_state = {"uplink": None}

    def _relay_state() -> dict:
        from .relay_uplink import unconfigured_state

        uplink = relay_state["uplink"]
        return unconfigured_state() if uplink is None else uplink.state()

    app = build_app(
        manager,
        token,
        started_at=time.monotonic(),
        mesh=mesh_manager,
        relay_state=_relay_state,
        gate_timeout=float(cfg["restart_approval_timeout"]),
        goto_timeout=float(cfg["goto_approval_timeout"]),
        shared_read_max_age=float(cfg["shared_read_max_age"] or 0),
    )
    # The window writes its state off the event loop (claunch-we4h7): the
    # writer starts here, in the daemon process, so a test that builds the app
    # directly keeps the inline write and no thread. The shutdown hook
    # registered by build_app flushes it.
    app["window"].start()

    # What this boot still has to do, readable from the first request that
    # lands (GET /api/health and /api/daemon both carry it; claunch-9akgh).
    # Set before the socket accepts so no reader can see a bound port with
    # no answer to "is it done" -- and before ``runner.setup()`` below, which
    # runs the startup handlers: the shims' first reconcile pass waits for
    # this phase to leave "restoring", and reading build_app's "ready" default
    # would let it run against an empty fleet (claunch-esmr3).
    app["boot"] = {
        "phase": "restoring",
        "done": 0,
        "total": 0,
        "started": time.monotonic(),
    }

    # Take the previous process's answers before the socket accepts a
    # request. This used to run inside ``start_builder`` below, after the
    # bind and after the fleet restore, so a rail poll that landed in that
    # window paid the whole cold build itself (2026-11-30: the first rail
    # request after a restart spent 0.424 s in collect.rows while the
    # restore only logged at +9 s; claunch-x8dqu). Bounded by
    # DISK_MAX_BYTES per warmed key -- two files today.
    app["shared_reads"].restore()

    # The cflow2 run cache (claunch-l2jh0.1) opens before anything can read
    # it. The definition sweep starts the moment the boot reads ``ready``
    # (it waits for that, not for this) and takes ``run_cache.current()``
    # then; opened after the restore -- the awaits between ``ready`` and the
    # clocks below let the sweep run first -- every start swept without a
    # cache, reusing and keeping nothing (claunch-l2jh0.4).
    from . import run_cache
    run_cache.install(paths.run_cache_db())

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    # aiohttp's own connection count, which the WebSocket registry cannot
    # see: /api/connections reports both, so a reader can tell the sockets
    # apart from the ordinary request traffic sharing the same per-peer
    # budget (daemon/connections.py).
    app["http_server"] = runner.server
    # Default shutdown_timeout is 60s per lingering connection — far longer
    # than the restart flow's patience (stop waits 10s, the successor's lock
    # grace is 15s). Keep teardown well inside that budget.
    site = web.TCPSite(runner, host, port, shutdown_timeout=3.0)
    try:
        await site.start()
    except OSError as exc:
        log.error("cannot bind %s:%s: %s", host, port, exc)
        await runner.cleanup()
        return 1

    actual_port = port
    server = getattr(site, "_server", None)
    if server is not None and server.sockets:
        actual_port = server.sockets[0].getsockname()[1]
    # The snapshot is taken here because here is the boot: what this process
    # serves is the content of its source directory at import, and that stops
    # being readable as soon as anyone edits or checks out anything.
    # tools/deploy_check.py is the reader.
    runtime_state.write_daemon_json(
        host, actual_port, code=runtime_state.code_snapshot()
    )
    if bound is not None:
        bound["port"] = actual_port
    log.info("listening on http://%s:%s", host, actual_port)
    # Bring the fleet back now that the port answers. This is the boot's
    # longest stretch (11.7s for 33 adopted sessions on 2026-10-21,
    # claunch-9akgh); the async variant yields between records, so a page
    # that connects during it reads `boot: {phase: restoring, done, total}`
    # and can say what is happening instead of showing the previous daemon's
    # last frame. The restore stays before the clocks below on purpose:
    # every one of them drives sessions that must exist by then.
    def _boot_progress(done: int, total: int) -> None:
        app["boot"]["done"] = done
        app["boot"]["total"] = total

    failed = await manager.restore_all_async(progress=_boot_progress)
    app["boot"]["done"] = app["boot"]["total"]
    app["boot"]["phase"] = "ready"
    # Keep the dashboard's two hottest polls warm now that the fleet is back
    # (claunch-0ephi.10). Started here, not in ``build_app`` (which every test
    # calls), and after the restore so the first build already sees every
    # session instead of an empty registry.
    app["shared_reads"].start_builder(app)
    # The member-edge migration kept every used pair because the lineage was
    # not there at load; now it is (claunch-noib2).
    try:
        mesh_manager.compact_migrated_whitelists()
    except Exception:  # noqa: BLE001 - a boot step, never fatal
        log.exception("compacting migrated mesh whitelists failed")
    # The deploy backfill of tree ownership and session locations
    # (claunch-fnu6g A): after the restore, so the live sessions exist; in a
    # thread, because it asks git about every session's checkout. Only once
    # it has run does this daemon refuse an rw run to an ro session.
    async def _tree_backfill() -> None:
        from . import tree_access

        try:
            live = [s for s in manager.list() if not getattr(s, "exited", False)]
            roles = {s.sdef.name: api_mod.session_roles(app, s.sdef.name) for s in live}
            found: list = []
            report = await asyncio.to_thread(
                tree_access.backfill, live, roles_of=lambda n: roles.get(n, []),
                set_location=lambda n, loc: found.append((n, loc)),
                boot_id=str(app.get("boot_id") or ""), enforce=False)
            for name, loc in found:  # the registry is written on the loop
                with contextlib.suppress(Exception):
                    manager.set_location(name, loc)
            tree_access.STATE.enforced = True
            log.warning("%s", tree_access.report_text(report))
        except Exception:  # noqa: BLE001 - a boot step, never fatal
            log.exception("tree ownership backfill failed; the start check stays off")

    asyncio.ensure_future(_tree_backfill())
    # The boards whose settings already ask to be served (claunch-wjty1). It
    # runs AFTER the port answers, like the fleet restore above, because a
    # serve takes seconds to open a 1.4GB store and nothing reads it until a
    # board call arrives. Keyed off ``beads.bd_serve.<board>`` only: a board
    # with no entry starts nothing, which is what the setting has always meant.
    #
    # In a THREAD: starting a serve waits up to READY_TIMEOUT for its
    # ``/v0/beads/ready``, and that wait on the event loop would stall every
    # request the freshly-bound port just started accepting.
    # The retired `claunch-default` pin (claunch-58gv7): removed once, BEFORE
    # the serve bootstrap, so this boot never starts a serve for an alias
    # name. Only a pin naming a registered workspace's own database is
    # removed; any other is kept and logged (beads_db.retire_default_pin).
    # Here and not in `build_app` for the reason the relay migrations give.
    try:
        outcome = await asyncio.to_thread(beads_db.retire_default_pin)
        if outcome["ran"]:
            log.info("beads: retired default board pin: %s", outcome)
    except Exception:  # an unwritable config must not stop the daemon
        log.exception("beads: retiring the claunch-default pin did not run")
    with contextlib.suppress(Exception):
        await asyncio.to_thread(
            bd_serve_mod.bootstrap,
            api_mod._beads_serve_manager(app), app.get("beads_board_root"))
    # build_app swept the retired records it could see, and it saw none: the
    # registry had not been read yet. The records restore_all just retired
    # owe the board the same sweep, or their in_progress issues keep
    # claiming a session that is not running (see the call in build_app).
    app["beads"].sessions_exited(manager.take_retired_for_sweep())
    if failed:
        # The cause of each one is already in the log — restore_all logs the
        # traceback where it catches. What belongs here is the set, said once,
        # which is the thing boot output is read for; a warning per name said
        # the same sentence a second time and no more than that.
        log.warning(
            "failed to restore %d session(s): %s",
            len(failed), ", ".join(failed),
        )
    restored = [s.sdef.name for s in manager.list() if not s.exited]
    retired = [s.sdef.name for s in manager.list()
               if s.exited and s.sdef.name not in manager.restore_queue]
    if restored:
        log.info("restored sessions: %s", ", ".join(restored))
    if retired:
        log.info(
            "kept %d exited session record(s), respawnable: %s",
            len(retired),
            ", ".join(retired),
        )
    # The same check `claunch daemon start/restart` prints: this daemon keeps
    # serving, and refuses sessions on these profiles with the same message.
    try:
        for problem in providers.compact_problems().values():
            log.error("%s -- sessions on this profile are refused", problem)
    except Exception:
        log.exception("could not check profiles for auto_compact_at")
    # Now that this daemon is announced, settle the account of the boot: read
    # (and clear) whatever asked for it, append this boot to the ledger the
    # next one will compare against, and turn both into debts. Done here
    # rather than at delivery time because the requests file is the *previous*
    # daemon's epitaph -- anything that appends to it after this point belongs
    # to the next restart, not this one.
    boot = runtime_state.read_daemon_json() or {}
    debts = restart_notice.note_boot(
        pid=boot.get("pid") or os.getpid(),
        started_at=boot.get("started_at") or "",
        version=boot.get("version") or "",
        port=actual_port,
        restored=list(manager.resumed_busy),
    )
    if debts:
        log.info(
            "restart notice: %d owed by this boot (%s)",
            len(debts),
            ", ".join(sorted({d["kind"] for d in debts})),
        )

    from .relay_settings import RelaySettings

    relay_settings = RelaySettings(actual_port, lambda pool: _wire_federation(mesh_manager, pool))
    await relay_settings.start()
    # The `claunch-default` → `claunch` move (claunch-k4trz item 4): the split
    # into a local-only `inbox` board keeps today's issues on `claunch`, so
    # the relay entry that carried them has to name `claunch` or the split
    # silently stops handing out a board that used to go out. Same place and
    # it runs here and not in `build_app`, which every test calls: a
    # migration may not write the operator's config from a harness. It runs
    # AFTER `relay_settings.start()` because it reads the relay rows this
    # daemon actually has.
    try:
        outcome = store.migrate_inbox_allow()
        if outcome["ran"]:
            log.info("beads allow_boards inbox migration: %s", outcome)
    except Exception:  # an unwritable config must not stop the daemon
        log.exception("beads: allow_boards inbox migration did not run")
    # pool_push_remote -> pool_remotes["*"] (claunch-r1u0c), here for the same
    # reason: a migration does not write the operator's config from a harness.
    try:
        moved = store.migrate_pool_remotes()
        if moved["ran"]:
            log.info("pool_remotes migration: %s", moved)
    except Exception:  # an unwritable config must not stop the daemon
        log.exception("pool_remotes migration did not run")
    relay_state["uplink"] = relay_settings.pool
    app["relay_settings"] = relay_settings
    p2p_hub = _start_p2p(cfg, actual_port, token)
    app["p2p"] = p2p_hub
    mesh_manager.start()
    # Before any clock reads a v2 run: this daemon's run slots written before
    # the daemon qualifier move to <session>@<daemon>, once (claunch-9jmdz).
    from . import cflow2_slots

    try:
        await asyncio.to_thread(cflow2_slots.run_at_start, manager)
    except Exception:  # noqa: BLE001 - old slots stay readable where they are
        log.exception("cflow2 slots: start-time move failed; old slots stay in place")
    ask_clock = cflow_clock.AskClock()
    ask_clock.start()
    reminder_clock = session_reminder.SessionReminderService(
        manager, mesh_manager, window=app["window"])
    manager.exit_hooks.append(reminder_clock.session_exited)
    reminder_clock.start()
    window_reminder_clock = window_mod.WindowReminderClock(manager, app["window"])
    window_reminder_clock.start()
    # Keep a waiting session's prompt cache warm (claunch-uz50d): pings idle
    # sessions in a window episode (at most two hours) or under a keep timer.
    from . import keepwarm as keepwarm_mod
    keepwarm_clock = keepwarm_mod.KeepWarmClock(manager, app["window"])
    app["keepwarm"] = keepwarm_clock
    keepwarm_clock.start()
    # Each running session's state summary (working/job/person/asleep/waiting/
    # holding-result/stalled/error) and the parent alert on a turn to
    # stalled, error or a gone target (claunch-hco3e).
    from . import session_state

    # claunch-0d6c2: old cflow2_child_stall* keys are no longer read; a
    # warning names the new switch (notify_parent) at every boot.
    session_state.warn_legacy_stall_config()
    session_state_clock = session_state.StateClock(app)
    manager.exit_hooks.append(session_state_clock.session_exited)
    manager.settle_hooks.append(session_state_clock.session_settled)
    session_state_clock.start()
    # Ends the window's holders at 90% memory in use (claunch-yl2gy).
    from . import memory_guard

    memory_guard_clock = memory_guard.MemoryGuardClock(app["window"], manager)
    # Below 80%, the creates the guard left waiting are made without the
    # person who was asked (claunch-gdy6i).
    spawn_gate_clock = app.get("spawn_gate")
    if spawn_gate_clock is not None:
        spawn_gate_clock.install(memory_guard_clock)
    memory_guard_clock.start()
    # Measures every session's process tree once a second and ends the
    # process that takes it over its limit, on a thread of its own
    # (daemon.session_memory_*; 2026-12-11).
    from . import session_memory

    session_memory_watch = session_memory.SessionMemoryWatch(
        manager, loop=asyncio.get_running_loop())
    session_memory.install(session_memory_watch)
    session_memory_watch.start()
    # Logs which of the daemon's structures hold the heap, from a thread of
    # its own (claunch-lrt95.5).
    from . import heap_census

    heap_census.set_enabled(bool(cfg.get("heap_census", True)))
    heap_census_clock = heap_census.HeapCensusClock(
        lambda: [("app", app), ("manager", manager), ("mesh", mesh_manager),
                 *heap_census.module_roots()]
    )
    app["heap_census_clock"] = heap_census_clock
    heap_census_clock.start()
    # Counts what the daemon's own descriptors point at and logs it once the
    # count is large and growing (claunch-ked8t).
    from . import fd_census

    fd_census_clock = fd_census.FdCensusClock()
    app["fd_census_clock"] = fd_census_clock
    fd_census_clock.start()
    # Ends a judged run's root that kept the window past the grace
    # (claunch-az237.8).
    from . import window_verdict

    verdict_clock = window_verdict.VerdictClock(app["window"], manager)
    verdict_clock.start()
    # The unwindowed-load scan (daemon/window_unwindowed.py): its own thread,
    # never the loop's.
    unwindowed_clock = app.get("window_unwindowed")
    if unwindowed_clock is not None and hasattr(unwindowed_clock, "start"):
        unwindowed_clock.start()
    # A cleanup refused for a busy window is retried here instead of by the
    # session that asked: its turn is over by then (claunch-q4cqy.2).
    from . import artifact_cleanup_api

    app["artifact_cleanup_clock"] = asyncio.ensure_future(
        artifact_cleanup_api.scheduled_clock(app, app["artifact_cleanup"]))
    from .delayed_sweep import Clock as DelayedSweepClock
    delayed_sweep_clock = DelayedSweepClock(manager, window=app["window"], batch=True)
    delayed_sweep_clock.start()
    # Merge train, shadow mode (claunch-ary2g.1.2): records train verdicts only.
    from .merge_train import Clock as MergeTrainClock
    merge_train_clock = MergeTrainClock(manager, mesh_manager)
    merge_train_clock.start()
    # The landing audit, on the daemon's clock (claunch-te1s5): the leader's
    # standby rotation is no longer the only reader that compares its queue
    # with the forge, and the daemon outlives a stopped or held leader. Row
    # insertion is gated by daemon.landing_audit_enqueue; the report is kept
    # on the clock either way.
    from .landing_audit_clock import Clock as LandingAuditClock

    landing_audit_clock = LandingAuditClock(manager, mesh_manager,
                                            window=app.get("window"))
    landing_audit_clock.start()
    app["landing_audit_clock"] = landing_audit_clock
    # The leader checkout's git activity, posted to its fixed thread
    # (claunch-llc2m): read from the reflogs, so a stopped leader or a person
    # running git in the same folder is recorded too.
    from .git_activity_clock import install as install_git_activity

    git_activity_clock = install_git_activity(app, manager, mesh_manager)
    git_activity_clock.start()
    # A HOLD-UNTIL is released when its prerequisite lands (claunch-wq4z6).
    from .hold_until_clock import install as install_hold_until

    hold_until_clock = install_hold_until(app)
    hold_until_clock.start()
    # gds6 page link cards: their status read and the answer notice (claunch-qssy1).
    from .link_card_clock import install as install_link_card_clock

    link_card_clock = install_link_card_clock(app)
    link_card_clock.start()
    # Queued leases: timers, session-end cleanup and notices (claunch-0fm1r.1).
    from .lease_clock import install as install_lease_clock

    lease_clock = install_lease_clock(app, mesh_manager)
    lease_clock.start()
    ping_clock = cflow_clock.StallPingClock(manager)
    ping_clock.start()
    window_clock = cflow_clock.WindowClock(manager)
    window_clock.start()
    timer_clock = cflow_clock.TimerClock(manager)
    timer_clock.start()
    checklist_clock = cflow_clock.ChecklistClock(manager)
    checklist_clock.start()
    # A restart hold survives this boot (claunch-uvm1o): its card reopens
    # from the file. The restarts it deferred are what this boot is, so the
    # deferrals go -- before the clock claims anything new.
    from . import restart_hold
    try:
        restart_hold.on_boot()
    except Exception:  # noqa: BLE001 -- a hold record must not stop a boot
        log.exception("restart hold: boot settle failed")
    restart_clock = cflow_clock.RestartClock(manager, boot_id=app["boot_id"])
    restart_clock.start()
    # What restart commands left running, kept current for the session
    # list and the terminal's process line (claunch-ihwel).
    procs_clock = session_procs.RefreshClock()
    procs_clock.start()
    trigger_clock = cflow_clock.TriggerClock(manager, mesh_manager)
    trigger_clock.start()
    round_clock = cflow_clock.RoundStartClock(manager)
    round_clock.start()
    # One cflow2 run index for the daemon (claunch-gq6pq): the run event
    # clock and merge_status.leader_runs (git activity, landing audit, merge
    # train) share it, and the daemon's own run writes reach it at once.
    # Its slots, and the definition sweep's verdicts, are kept on disk
    # across restarts (claunch-l2jh0.1) in the cache opened before the
    # socket accepted (claunch-l2jh0.4).
    from . import run_index
    shared_run_index = run_index.install(manager, cache=run_cache.current())
    event_clock = cflow_clock.RunEventClock(manager, mesh_manager, run_index=shared_run_index)
    # A reviewer the workflow ends on its own is told to the person on the
    # notification channel, not asked (claunch-5aysr).
    event_clock.on_reviewer_ended = (
        lambda driver, reviewer, reason:
        app["kill_gate"].note_auto(driver, reviewer, reason)
    )
    # The next run of the same driver asks for the reviewers the settle reap
    # ended (claunch-4hpjw): the daemon files it, with a five-minute card.
    from . import reviewer_recycle
    from .api import _deliver_to_session

    async def _recycle(driver, run_id, successor, slot, reviewers):
        board = app.get("beads")
        await reviewer_recycle.recycle(
            gate=app["resume_gate"], driver=driver, run_id=run_id,
            successor=successor, slot=slot, reviewers=reviewers,
            comment=reviewer_recycle.board_comment(board) if board is not None else None,
            tell=lambda name, text: _deliver_to_session(manager, name, text),
        )

    event_clock.on_successor = _recycle
    # A crashed driver is reported to its parent from the exit itself, once
    # -- never re-read off state, which re-sent every dead run at each boot.
    manager.exit_hooks.append(event_clock.session_exited)
    event_clock.start()
    # cflow v2: waits, monitors, delegation budgets and the session
    # executors (daemon/cflow2_clock.py). Off by config -> v2 delegations
    # fall back to the next executor and nothing types into a v2 driver.
    cflow2_clock = None
    if cflow2_clock_mod.enabled():
        from . import mcp_endpoint as mcp_endpoint_mod

        # A waited-on driver's MCP liveness (claunch-5qb5u): seconds since its
        # last /mcp call, or None when this daemon holds no session for it.
        # The endpoint is installed with the app (api.create_app) and may be
        # absent in a build that never wired it; then the signal stays off.
        def _mcp_idle(session: str) -> Optional[float]:
            endpoint = app.get(mcp_endpoint_mod.APP_KEY)
            read = getattr(endpoint, "mcp_idle_seconds", None)
            return read(session) if callable(read) else None

        cflow2_clock = cflow2_clock_mod.Cflow2Clock(
            manager, poll=cflow2_clock_mod.poll_from(), mesh=mesh_manager,
            # the re-nudge records outlive a restart (claunch-trh9f.5)
            renudge_store=paths.daemon_dir() / cflow2_clock_mod.RENUDGE_STORE,
            mcp_idle=_mcp_idle,
        )
        # An ownership refusal files a request a person approves
        # (claunch-bxqxw); the store is the API's (api.create_app).
        cflow2_clock.tree_requests = app.get("tree_requests")
        cflow2_clock.start()
        # The merger grant measures the same slot directories the landing
        # push does (claunch-c1l4x): a run whose only slot directory was
        # announced through POST /api/cflow2/slot and has no live session
        # standing in it is in the cflow2 clock's extra_cwds and nowhere else.
        trigger_clock.cwds_fn = cflow2_clock.trigger_cwds
        # A session's side runs end with it (docs/cflow-v2.md 2.9).
        manager.exit_hooks.append(cflow2_clock.session_exited)
        # A failed record's resource-table entries go when a person settles it
        # (docs/cflow-v2.md 2.17.2).
        manager.settle_hooks.append(cflow2_clock.session_settled)
        _wire_cflow2_hooks(mesh_manager, cflow2_clock)
    app["cflow2_clock"] = cflow2_clock
    # The gates already waiting on a person when the registry came in are
    # recorded once (claunch-6vq2m.1); a registry that has done so skips it.
    # Off the loop: it reads every unarchived session's run once.
    gates = app.get("gates")
    if gates is not None:
        from . import gate_registry

        app["gate_backfill"] = asyncio.create_task(
            asyncio.to_thread(gate_registry.backfill, gates, list(manager.list()))
        )
    app["trash_sweep"] = _start_trash_sweep()
    # Report timers an agent set for itself (daemon/agent_timers.py). The
    # clock outlives the session's turns; the pause across this daemon's own
    # downtime is accounted for inside start(), in a worker -- the pass reads
    # every ledger on disk and the boot waits here for it (claunch-1hpmj). A
    # session's real ending drops its timers; a hold or a pause keeps them,
    # and a fire wakes the session.
    from . import agent_timers as agent_timers_mod

    agent_timer_clock = agent_timers_mod.TimerClock(manager)
    await agent_timer_clock.start()
    manager.exit_hooks.append(agent_timers_mod.session_ended)
    app["agent_timers"] = agent_timer_clock
    # Watching another session's cflow run (claunch-ijg51.1): the read tool's
    # HTTP side plus the delivery loop that reads watched journals.
    from . import cflow_watch as cflow_watch_mod

    watch_board = cflow_watch_mod.WatchBoard(manager, mesh_manager)
    app["cflow_watch"] = watch_board
    watch_board.start()
    # An ended session's pytest basetemps go with it (claunch-4zc51.2), and
    # the ones whose session ended while no daemon was up go now. Wired here
    # and not in create_app: tests build apps over registries of made-up
    # names, and this deletes real directories under C:/t.
    reaper = basetemp_reaper.BasetempReaper(
        basetemp_reaper.registry_view(manager),
        # A session holding the window is writing into its basetemp right
        # now; the periodic pass leaves it alone (claunch-ssroc).
        grants=basetemp_reaper.window_grants(app["window"]),
    )
    manager.exit_hooks.append(reaper.session_exited)
    reaper.reap_ended()
    # ...and while sessions are still running: a live session's old sweep
    # generations, and names no session owns, once per tick (claunch-ssroc).
    reaper_clock = basetemp_reaper.BasetempClock(reaper)
    reaper_clock.start()
    # The PR page's rows that carry no title: the list handler reads the title
    # cache only, and the ``gh`` lookups that fill it are allowed from here —
    # no other process (a test, a CLI read) may start them.
    pr_stamps.enable()
    # Published so the dashboard can report what these two are holding. Only
    # the two that type into a driving session on a timer: those are the ones
    # a person watching a terminal has no way to see coming, and the ones
    # whose silence is ambiguous — configured-and-armed and
    # configured-but-dead look identical from outside.
    app["session_reminder"] = reminder_clock
    # The dashboard's cflow timer readout consumes the cflow source's proxy
    # surface from the session-level service.  Keep this key for the existing
    # API while the runtime owner is published above under its real name.
    app["cflow_clocks"] = {"reminder": reminder_clock, "ping": ping_clock}
    # Last, and only now: the sessions restore brought back are alive but
    # nothing is driving them. Started after the server is up because a nudge
    # can send an agent straight back to the API it was using.
    resume_nudge = resume.ResumeNudge(
        manager,
        manager.resumed_busy,
        # Sessions whose await_daemon_restart call lived through this restart
        # get it as that call's result, not as a typed notice (claunch-2ybw3.4).
        exclude=resume.restart_waiters(manager),
        # The sessions whose conversation was not there to reopen. They get a
        # different message and the re-briefing, which is why the mesh manager
        # comes along — it is half of what a re-briefing is made of.
        blank=manager.resumed_blank,
        # Idle at the shutdown but writing shortly before it: a restart may
        # have killed the background command its agent was waiting on.
        recent=resume.recent_idle(manager.resumed_idle, work=manager.resumed_idle_work),
        # Operator sessions hear of every restart, whatever they were doing
        # (claunch-gi7g4): their runs park on purpose, so neither list above
        # reaches them.
        operators=resume.operator_sessions(
            [*manager.resumed_busy, *manager.resumed_idle, *manager.resumed_blank],
            operators=app.get("operators_v2"),
            mesh_mgr=mesh_manager,
        ),
        mesh_mgr=mesh_manager,
    )
    resume_nudge.start()
    # Their parents hear of it too (claunch-tb1ux): a milestone scheduler
    # parked on a worker's run has no other event saying the worker came
    # back. A person's respawn or resume, and a delayed record started
    # later, are told the same way; a held wake is not a restart.
    # Kept referenced: a bare task may be collected before it runs.
    child_restart_tasks = [asyncio.create_task(child_restart.announce(
        manager,
        [*manager.resumed_busy, *manager.resumed_idle, *manager.resumed_blank],
        child_restart.WHY_DAEMON_RESTART,
    ))]
    manager.respawn_hooks.append(child_restart.respawn_hook(manager))
    manager.delayed_wake_hooks.append(child_restart.delayed_hook(manager))

    def _delayed_woken(session) -> None:
        # Whether a codex restore came back blank is decided by its launch,
        # which for a delayed record ran after the nudge above was built.
        name = session.sdef.name
        if name in manager.resumed_blank:
            return
        if harness_mod.codex_restores_blank(session.sdef):
            manager.resumed_blank.append(name)
            resume_nudge.adopt_blank(name)

    manager.delayed_wake_hooks.append(_delayed_woken)
    # The sessions restore_all filed as delayed (claunch-0j6gb.2), started in
    # priority order a few seconds apart; any use starts one at once.
    def _roles_of(name):
        return [
            role for m in mesh_manager.meshes_for_session(name)
            for role in (m.get("roles") or [m.get("role")])
        ]

    queue = restore_queue.RestoreQueue(manager, roles_of=_roles_of)
    queue.start()
    # The dashboard reads its progress off the session list (claunch-v4uyt);
    # a host relaunch's queue joins it there (claunch-hor3b.2).
    app["restore_queue"] = restore_queue.Queues(queue)
    # A host that goes away from here on takes its sessions with it while
    # this daemon stays up; the watch relaunches them as a restart without
    # the host would (claunch-hor3b.1), and each pass gets the restore queue
    # and resume nudge a boot gives its restore -- the boot's own have run.
    host_followups = []

    def _after_host_relaunch(result) -> None:
        if result.delayed:
            again = restore_queue.RestoreQueue(
                manager, roles_of=_roles_of, names=result.delayed,
            )
            again.start()
            host_followups.append(again)
            app["restore_queue"].add(again)
        nudge = resume.ResumeNudge(
            manager,
            result.busy,
            blank=result.blank,
            recent=resume.recent_idle(result.idle, work=result.idle_work),
            operators=resume.operator_sessions(
                [*result.busy, *result.idle, *result.blank],
                operators=app.get("operators_v2"),
                mesh_mgr=mesh_manager,
            ),
            mesh_mgr=mesh_manager,
        )
        nudge.start()
        host_followups.append(nudge)
        child_restart_tasks.append(asyncio.create_task(child_restart.announce(
            manager, [*result.busy, *result.idle, *result.blank],
            child_restart.WHY_DAEMON_RESTART,
        )))

    host_watch_task = (
        asyncio.create_task(host_watch.watch(
            manager, lambda: _connect_pty_host(cfg), on_relaunch=_after_host_relaunch,
        ))
        if pty_host is not None else None
    )
    # Started alongside it, and deliberately not merged into it: the nudge is
    # allowed to give up on a session that is working again, and this is not
    # (see restart_notice's module docstring). Where both are owed, whichever
    # lands first makes the other redundant -- and if that is this one, the
    # nudge reads the session as driven and stands down, which is right.
    # A session's open windows (claunch-yoqw5) ride its restart notice: the
    # restart is when a `window run` client dies and its place waits.
    restart_notice_task = restart_notice.RestartNotice(
        manager, extra_lines=app["window"].open_window_lines_for,
        extra_told=app["window"].open_windows_told)
    restart_notice_task.start()
    # The listening socket can die under the daemon while everything else
    # lives on (see _listener_watchdog); this is what brings it back.
    site_box = {"site": site}
    listener_task = asyncio.ensure_future(
        _listener_watchdog(site_box, runner, host, actual_port)
    )
    # The saved model of a session drifts from the one it answers on the
    # moment somebody uses the harness's own model switch; this closes that.
    model_clock_task = asyncio.ensure_future(_model_reconcile_clock(manager))
    # Idle sessions give their program back and wake on use (claunch-5l35i).
    # Operator sessions carry keep-alive, granted once (claunch-higqx,
    # claunch-rbl1f): grant now for the ones restore brought back, then before
    # every hold pass. The grant is never repeated for a session that has it,
    # so a flag the user cleared is left alone here.
    keepalive = functools.partial(_operator_keepalive, manager, app, mesh_manager)
    keepalive()
    hold_clock = hold_mod.HoldClock(manager, before=keepalive)
    hold_clock.start()
    # Idle ``bd serve`` children are stopped and started again on the next
    # read (claunch-k0cs6.1). The manager was built by the boot bootstrap.
    serve_idle_clock = _start_serve_idle_clock(app)
    # A session stopped on a usage limit is paused (claunch-ijot0).
    fault_pause_clock = fault_pause.FaultPauseClock(manager)
    fault_pause_clock.start()
    # A session the provider answered with 529 is typed "Nth continue" on a
    # backoff (claunch-qot08).
    overload_continue_clock = overload_continue.OverloadContinueClock(manager)
    overload_continue_clock.start()

    try:
        await app["shutdown_event"].wait()
        log.info(
            "shutdown requested%s %s",
            " (restart)" if app["restart_requested"] else "",
            _shutdown_who(app),
        )
    except asyncio.CancelledError:
        log.info("cancelled; shutting down")
    finally:
        # Announce before anything is torn down: attached CLIs must learn this
        # is a daemon stop/restart (reattach later) before shutdown_all makes
        # their sessions look like programs that exited on their own.
        teardown = _Teardown()
        if host_watch_task is not None:
            await teardown.step("host_watch", _stop_clock(host_watch_task))
        await teardown.step("notify_shutdown", notify_shutdown(app))
        await teardown.step("relay_settings", relay_settings.close())
        if p2p_hub is not None:
            await teardown.step("p2p", p2p_hub.stop())
        listener_task.cancel()
        try:
            await listener_task
        except (asyncio.CancelledError, Exception):
            pass
        model_clock_task.cancel()
        try:
            await model_clock_task
        except (asyncio.CancelledError, Exception):
            pass
        await teardown.step("hold_clock", hold_clock.stop())
        if serve_idle_clock is not None:
            await teardown.step("bd_serve_idle_clock", serve_idle_clock.stop())
        await teardown.step("fault_pause_clock", fault_pause_clock.stop())
        await teardown.step("overload_continue_clock", overload_continue_clock.stop())
        await teardown.step("restore_queue", queue.stop())
        await teardown.step("resume_nudge", resume_nudge.shutdown())
        for followup in host_followups:
            await teardown.step(
                "host_relaunch",
                followup.stop() if isinstance(followup, restore_queue.RestoreQueue)
                else followup.shutdown(),
            )
        # Undelivered debts stay on disk; shutdown only stops offering them.
        await teardown.step("restart_notice", restart_notice_task.shutdown())
        # Pending wind-downs are dropped, not finished: shutdown_all below
        # ends every session the daemon's way, and they come back on restart.
        await teardown.step("beads", app["beads"].cancel_all())
        await teardown.step("basetemp_clock", reaper_clock.shutdown())
        await teardown.step("checklist_clock", checklist_clock.shutdown())
        await teardown.step("restart_clock", restart_clock.shutdown())
        await teardown.step("procs_clock", procs_clock.shutdown())
        await teardown.step("trigger_clock", trigger_clock.shutdown())
        await teardown.step("event_clock", event_clock.shutdown())
        await teardown.step("cflow_watch", watch_board.shutdown())
        if cflow2_clock is not None:
            await teardown.step("cflow2_clock", cflow2_clock.shutdown())
        await teardown.step("ping_clock", ping_clock.shutdown())
        await teardown.step("window_reminder_clock", window_reminder_clock.shutdown())
        await teardown.step("keepwarm_clock", keepwarm_clock.shutdown())
        await teardown.step("session_state_clock", session_state_clock.shutdown())
        await teardown.step("memory_guard_clock", memory_guard_clock.shutdown())
        session_memory_watch.stop()
        run_index.uninstall()
        await teardown.step("heap_census_clock", heap_census_clock.shutdown())
        await teardown.step("fd_census_clock", fd_census_clock.shutdown())
        await teardown.step("verdict_clock", verdict_clock.shutdown())
        if unwindowed_clock is not None and hasattr(unwindowed_clock, "shutdown"):
            await teardown.step("window_unwindowed_clock", unwindowed_clock.shutdown())
        await teardown.step("artifact_cleanup_clock", _stop_clock(app["artifact_cleanup_clock"]))
        await teardown.step("delayed_sweep_clock", delayed_sweep_clock.shutdown())
        await teardown.step("merge_train_clock", merge_train_clock.shutdown())
        await teardown.step("landing_audit_clock", landing_audit_clock.shutdown())
        await teardown.step("git_activity_clock", git_activity_clock.shutdown())
        await teardown.step("hold_until_clock", hold_until_clock.shutdown())
        await teardown.step("link_card_clock", link_card_clock.shutdown())
        await teardown.step("lease_clock", lease_clock.shutdown())
        await teardown.step("reminder_clock", reminder_clock.shutdown())
        await teardown.step("ask_clock", ask_clock.shutdown())
        await teardown.step("mesh", mesh_manager.shutdown())
        runtime_state.remove_daemon_json()
        # The restart mode (claunch-xnnct.1): "keep" leaves the sessions
        # running in the PTY host for the successor to adopt.
        mode = app.get("restart_mode") or "stop"
        # The watch may have replaced the host this boot connected to.
        if pty_host is not None:
            from . import pty_backend

            pty_host = pty_backend.installed_host()
        if pty_host is None or pty_host.closed.is_set():
            mode = "stop" if mode == "keep" else mode
        log.info("teardown mode: %s", mode)
        # Runs reaped while the sessions go down are recorded as ended by
        # this teardown, not as crashes (claunch-hco3e).
        with contextlib.suppress(Exception):
            app["window"].note_teardown("restart" if app["restart_requested"] else "stop")
        await teardown.step("sessions", manager.shutdown_all(
            mode=mode, reason="restart" if app["restart_requested"] else "stop"))
        if pty_host is not None:
            await teardown.step("pty_host", asyncio.to_thread(_close_pty_host, pty_host, mode))
        # Sockets before the runner: aiohttp's server shutdown waits up to
        # its shutdown_timeout for open connections, and a terminal socket
        # is never idle-closed on its own. Closing them first (concurrently
        # and bounded -- see api.close_websockets) takes that wait out of
        # the restart; the shutdown hook closes them again, which is a no-op.
        await teardown.step("websockets", close_websockets(app))
        # The ``bd serve`` children this daemon owns. They are session leaders
        # (``start_new_session``, so a group kill can reach the
        # ``bd db-proxy-child`` each one starts), which also means NOTHING
        # about this process dying reaches them. Stop them here or every
        # clean shutdown and restart leaves a serve holding its board's store
        # open with no owner (claunch-k4trz).
        serve_manager = app.get("bd_serve")
        if serve_manager is not None:
            await teardown.step(
                "bd_serve", asyncio.to_thread(_stop_beads_serve, app))
        # The app's own on_shutdown/on_cleanup hooks run in here.
        await teardown.step("http runner", runner.cleanup())
        teardown.report()
    pools.shutdown()
    # What the successor must carry beyond "restart me": today the profiled
    # boot (claunch-1owdq). ``plan`` is main's own dict -- a value read here
    # and handed to the spawn after the lock is released and the loop is
    # gone, which is later than any app attribute survives.
    if plan is not None:
        plan["profiling"] = bool(app.get("restart_profiling"))
    return RESTART_CODE if app["restart_requested"] else 0


def _stop_beads_serve(app) -> list:
    """Stop every ``bd serve`` the daemon owns, on a worker thread.

    Ownership is the ``ServeManager``'s own record of what it spawned or
    adopted — never the board registry. A daemon that resolved the registry
    and stopped what it found there took a LIVE serve out from under another
    daemon (measured: a test daemon cleared the real claunch board's address
    file while that serve answered 200). The orphan case — a child whose
    daemon was SIGKILLed — is ``bd_serve.reap_orphans`` at the next boot,
    which asks whether the parent is still alive instead of assuming it is.
    """
    manager = app.get("bd_serve")
    if manager is None:
        return []
    return manager.stop_all()


def _start_trash_sweep() -> asyncio.Task:
    """Delete the trees an earlier daemon moved aside for archive and did not
    get to delete (claunch-4p0st.1.1.1.1), on a worker thread: the walk is
    the same one that held the loop for 6.768s when archive ran it inline.
    Called on the running loop; the task is kept so it is not collected."""
    from .manager import sweep_sessions_trash

    return asyncio.create_task(asyncio.to_thread(sweep_sessions_trash))


async def _stop_clock(task) -> None:
    """Cancel a bare clock task and wait for it to finish.

    The task's own handler drains work it already started before releasing a
    measurement window grant, so awaiting the task is what keeps the grant held
    for the deletion (artifact_cleanup_api.scheduled_clock).
    """
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


class _Teardown:
    """Times the steps of a shutdown and names the slow ones in the log.

    The stretch between "shut down N live session(s)" and "spawning successor
    daemon" took anywhere from 3 s to 52 s across restarts with nothing in
    the log to say which step held it (claunch-t8bgj). Each step that runs
    past :data:`SLOW_TEARDOWN_STEP` is named with its time, and the total is
    said once at the end, so the next slow restart answers that from the log.
    """

    def __init__(self) -> None:
        self._started = time.perf_counter()
        self._slow: list = []
        self._failed: list = []

    async def step(self, name: str, awaitable) -> None:
        """Run one step; a step that raises is logged and the teardown goes on.

        Every step after a failing one still has to run, and ``_serve`` still
        has to return ``RESTART_CODE`` when a restart was asked for: an
        exception that left here skipped the rest of the teardown and the
        successor spawn, so a restart left the daemon down (claunch-5men0).
        Cancellation still passes through.
        """
        began = time.perf_counter()
        try:
            await awaitable
        except Exception:
            self._failed.append(name)
            log.exception("shutdown step %r failed", name)
        finally:
            took = time.perf_counter() - began
            if took >= SLOW_TEARDOWN_STEP:
                self._slow.append((name, took))
                log.info("shutdown step %r took %.1fs", name, took)

    def report(self) -> None:
        log.info(
            "shutdown teardown took %.1fs%s%s",
            time.perf_counter() - self._started,
            "".join(f"; {n} {t:.1f}s" for n, t in self._slow),
            f"; failed: {', '.join(self._failed)}" if self._failed else "",
        )


#: A shutdown step at least this long (seconds) is named in the log.
SLOW_TEARDOWN_STEP = 1.0


#: How often the watchdog looks at the listening socket.
LISTENER_POLL = 1.0
#: How often the saved model of each live session is checked against the
#: model it is actually answering on. Slow on purpose: the answer only
#: changes when a person switches model inside a harness, and a pass that
#: finds nothing writes nothing (see SessionManager.reconcile_models).
MODEL_RECONCILE_POLL = 60.0


def _listener_alive(site) -> bool:
    server = getattr(site, "_server", None)
    sockets = getattr(server, "sockets", None) or ()
    return any(s.fileno() != -1 for s in sockets)


async def _listener_watchdog(site_box: dict, runner, host: str, port: int) -> None:
    """Re-open the listening socket if asyncio closes it under us.

    On Windows the proactor's accept loop *closes the listening socket* when
    one accept fails with an OSError (``proactor_events._start_serving``):
    a client that gives up mid-handshake — a CLI health probe with a 3 s
    timeout against a busy daemon — completes AcceptEx with WinError 64, and
    from then on nothing listens on the port while the process, its
    sessions and its loop carry on. That was the 2026-09-11 14:27 outage:
    ``netstat`` showed no listener, the daemon showed 3.4 GB and a working
    loop. Seen as one asyncio error line in the log and nothing else.

    So: poll the socket, and when it is gone, start a new site on the same
    address. ``site_box`` is a one-key dict because the site object is
    replaced, and ``_serve``'s teardown must clean up the current one.
    """
    while True:
        await asyncio.sleep(LISTENER_POLL)
        site = site_box["site"]
        if _listener_alive(site):
            continue
        log.error(
            "listening socket on %s:%s is gone (asyncio closed it after a "
            "failed accept); re-opening", host, port,
        )
        try:
            await site.stop()
        except Exception:  # noqa: BLE001 — a dead site may refuse to stop
            pass
        new_site = web.TCPSite(runner, host, port, shutdown_timeout=3.0)
        try:
            await new_site.start()
        except OSError as exc:
            log.error("could not re-open %s:%s: %s (retrying)", host, port, exc)
            continue
        site_box["site"] = new_site
        log.info("listening again on http://%s:%s", host, port)


async def _model_reconcile_clock(manager) -> None:
    """Keep each session's saved model equal to the one it is answering on.

    Without this the definition keeps the creation-time choice for the whole
    life of the session, and the next daemon restart relaunches on it -- the
    ``/model`` switch silently undone, which is what this loop exists to stop
    (docs/session-model-persistence.md).

    ``persist`` reconciles too, and that is the one that matters at a restart;
    this timer is what keeps the dashboard and the saved definition agreeing
    in between, and what limits how much a crash (no clean shutdown, so no
    persist) can lose to one poll interval.
    """
    while True:
        await asyncio.sleep(MODEL_RECONCILE_POLL)
        try:
            changed = await asyncio.to_thread(manager.reconcile_models)
        except Exception:  # noqa: BLE001 -- a bad poll must not end the clock
            log.warning("model reconciliation pass failed", exc_info=True)
            continue
        if changed:
            # Only a pass that moved something pays for a write.
            try:
                await asyncio.to_thread(manager.persist)
            except Exception:  # noqa: BLE001
                log.warning(
                    "could not persist reconciled models for %s",
                    ", ".join(changed), exc_info=True,
                )


def _acquire_with_grace(
    lock: runtime_state.SingletonLock, *, timeout: float = 15.0, poll: float = 0.2
) -> bool:
    """Acquire the singleton lock, waiting out a predecessor that is draining.

    A restart stops the old daemon and spawns the new one right away, but the
    old process keeps holding the lock while its sessions shut down. Retry for
    a grace window instead of losing that race — while still exiting fast in
    the plain double-start case, where the lock holder is actually serving.

    A losing exit here is not necessarily a failure: this window is one
    successor's patience, and the caller that spawned it (``daemon_client``'s
    external stop+start flow, in particular) retries the whole spawn with its
    own backoff when the predecessor is still draining past it — see
    :func:`claude_launcher.daemon_client.restart`. Logged at INFO regardless,
    so a run that never comes back leaves a trail in ``daemon.log`` instead of
    the single line an exit used to leave.
    """
    deadline = time.monotonic() + timeout
    waited_log = False
    while True:
        if lock.acquire():
            return True
        if daemon_client.is_serving():
            return False
        if time.monotonic() >= deadline:
            log.info(
                "gave up waiting for the singleton lock after %.1fs — the "
                "predecessor still has not released it",
                timeout,
            )
            return False
        if not waited_log:
            waited_log = True
            log.info(
                "singleton lock is held and no daemon answers health checks "
                "— predecessor may still be draining; retrying for up to "
                "%.1fs",
                timeout,
            )
        time.sleep(poll)


def _start_uplink(actual_port: int):
    """Start the relay uplinks if any relay is configured.

    Every configured relay gets its own uplink and they run concurrently
    inside one :class:`~.relay_uplink.RelayPool`, so a daemon registered with
    a work relay and a home relay is reachable through both at once. The
    uplinks always dial the loopback address so the tunnel can't widen the
    daemon's own network exposure, regardless of the daemon's bind host.
    """
    from . import relay_uplink

    # A named instance sharing the config file with its siblings must not also
    # share their relay identity — suffix the default backend name so every
    # instance registers under its own directory entry.
    default_name = ""
    if paths.instance():
        import socket

        default_name = f"{socket.gethostname()}-{paths.instance()}"
    pool = relay_uplink.pool_from_config(
        store.relays_config(), local_host="127.0.0.1", local_port=actual_port,
        default_name=default_name,
    )
    if pool is None:
        return None, None
    for up in pool.uplinks:
        log.info("starting relay uplink %s → %s (backend %r)",
                 up.id, up.url, up.name)
    return pool, asyncio.ensure_future(pool.run())


def _start_p2p(cfg: dict, port: int, token: str):
    """The WebRTC hub for pages reached through a relay (claunch-mhzt4), or
    None when it is switched off or aiortc (``claunch[p2p]``) is absent --
    then the control socket never mentions P2P and nothing else changes."""
    from . import p2p

    if not cfg.get("p2p_enabled", True):
        return None
    if not p2p.available():
        log.info("P2P off: aiortc not installed (pip install 'claude-launcher[p2p]')")
        return None
    said = p2p.fit_checksum()
    if said:
        log.log(*said)
    hub = p2p.Hub(
        local_port=port,
        token=token,
        stun=list(cfg.get("p2p_stun") or []),
        probe_stun=list(cfg.get("p2p_probe_stun") or []),
        predict=int(cfg.get("p2p_predict") or 0),
    )
    hub.warm()
    log.info("P2P on: stun %s, port prediction window %d", hub.stun, hub.predict)
    return hub


def _wire_federation(mesh_manager: MeshManager, uplink) -> None:
    """Give the mesh manager a peer transport riding the relay uplink(s).

    ``uplink`` is a :class:`~.relay_uplink.RelayPool` in the daemon and a lone
    :class:`~.relay_uplink.RelayUplink` in the tests that drive one directly;
    both expose ``name``/``connected``/``peer_http``/``peer_list``/
    ``carrier_url``, which is all this wiring needs.

    The transport is one JSON POST per call, bridged to the peer daemon's
    ``/peer/*`` endpoint through the relay (PEER_OPEN). Transport-level
    failures surface as PeerUnreachable (the mirror may then queue durably);
    an HTTP-level rejection surfaces as plain MeshError (never queued).
    """
    from . import peer_client, relay_uplink
    from .mesh import PeerUnreachable

    async def post_raw(machine: str, path: str, raw: bytes) -> dict:
        try:
            resp = await uplink.peer_http(machine, raw)
        except relay_uplink.PeerError as exc:
            raise PeerUnreachable(str(exc)) from None
        try:
            status, payload = peer_client.parse_response(resp)
        except peer_client.PeerHttpError as exc:
            raise PeerUnreachable(
                f"peer {machine!r}: {exc}", status=exc.status
            ) from None
        if status >= 400:
            detail = payload.get("error") or f"HTTP {status}"
            raise MeshError(f"peer {machine!r} rejected {path}: {detail}")
        return payload

    async def peer_call(machine: str, path: str, body: dict) -> dict:
        return await post_raw(
            machine, path, peer_client.build_request(path, body, host=machine)
        )

    async def peer_call_encoded(machine: str, path: str, payload: bytes) -> dict:
        """``peer_call`` for a body already encoded off the event loop
        (``MeshManager._peer_post``, claunch-q8gbz): identical bytes and
        headers, only the encoding's thread is different."""
        return await post_raw(
            machine, path, peer_client.build_request_raw(path, payload, host=machine)
        )

    async def peer_stream(machine: str, path: str, body: dict):
        """The same request, answered by a response that is read live —
        the shadow terminal (``daemon/shadow.py``). Returns the open
        :class:`~.relay_uplink.PeerBridge`; the caller parses and closes it."""
        raw = peer_client.build_request(path, body, host=machine)
        try:
            return await uplink.peer_open(machine, raw)
        except relay_uplink.PeerError as exc:
            raise PeerUnreachable(str(exc)) from None

    mesh_manager.machine = uplink.name
    mesh_manager.peer_transport = peer_call
    mesh_manager.peer_transport_encoded = peer_call_encoded
    mesh_manager.peer_streamer = peer_stream
    mesh_manager.relay_connected = lambda: uplink.connected
    mesh_manager.relay_url_for = uplink.carrier_url
    mesh_manager.peer_lister = uplink.peer_list


def _pin_cflow2_package() -> None:
    """Serve the package's v2 workflows as they are now, for this daemon's
    whole life (claunch-nzrdb). The daemon runs an editable install: its
    Python is what it imported at start, while a checkout that moves on
    afterwards changes the YAML under it, and the old compiler then refused
    the new definitions ("unknown key ..."). The run page and the workflow
    pickers say when the copy on disk has moved on (``layers.drift_of``).
    A copy that cannot be made leaves the package directory in use."""
    from ..cflow2 import layers

    try:
        dest = layers.pin_package(paths.cflow2_package_dir())
    except OSError as exc:
        log.warning("could not pin the cflow v2 package workflows: %s", exc)
    else:
        log.info("cflow v2 package workflows pinned at %s", dest)


def _board_beads_dirs():
    """The ``.beads/`` directory of every registered workspace's board.

    The body lives in :func:`beads_service.startup_board_dirs` so the CLI's
    pre-spawn check (``daemon_client._check_shared_server``) asks the same
    question of the same boards this refusal does (claunch-0fnha).
    """
    return beads_service.startup_board_dirs()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="claunch-daemon")
    parser.add_argument(
        "--foreground",
        action="store_true",
        help="log to stderr too (for debugging; the CLI starts the daemon detached)",
    )
    parser.add_argument(
        "--name",
        metavar="NAME",
        help="run as the named daemon instance (tmux -L style; also settable "
        "via the CLAUNCH_DAEMON env var)",
    )
    args = parser.parse_args(argv)
    # Out of the environment before anything can inherit it.
    successor_port = os.environ.pop(SUCCESSOR_PORT_ENV, "")
    # The profiled-restart marker (daemon/profiling.py): present only when
    # this process was asked to profile itself, and popped here so no session
    # this daemon starts ever sees it. The capture is attached now, by pid:
    # a daemon launched *under* py-spy dies when the capture window ends
    # (py-spy kills the command it started, whatever it does about signals),
    # so the profiler attaches to this running process instead.
    profile_output = os.environ.pop(profiling.ENV_OUTPUT, "")
    profile_state = {"active": False, "output": None, "reason": ""}
    if profile_output:
        profile_state = profiling.start_capture(profile_output)
    if profile_state["active"]:
        log.info(
            "profiled boot: py-spy (pid %s) sampling this daemon -> %s",
            profile_state["tracer"],
            profile_state["output"],
        )
    elif profile_output:
        log.warning(
            "profiled boot: capture did not start (%s); the daemon runs unprofiled",
            profile_state["reason"],
        )
    # First thing, before this process opens a file: every live session costs
    # the daemon at least a PTY pair, so its descriptor count grows with the
    # sessions it hosts. A daemon hosting 103 sessions held 705 descriptors
    # against a soft limit of 1024 while the hard limit was 1048576, and
    # artifact_cleanup then failed every item with EMFILE (claunch-wo1zj.1).
    # Never fatal -- a daemon that cannot raise the ceiling keeps the one it
    # was started with. Logged below, where a log first exists.
    open_file_limit = open_files.raise_soft_limit()
    if args.name:
        # Into the environment (not a variable) so every paths.instance()
        # call — and any child process — sees the same instance.
        name = paths.select_instance(args.name)
        if name:
            os.environ[paths.INSTANCE_ENV] = name
        else:
            os.environ.pop(paths.INSTANCE_ENV, None)
    # A daemon started straight from a shell (``--name``/``CLAUNCH_DAEMON``
    # without the CLI) still gets its instance's home, config and port. One
    # the CLI auto-started inherited them already; apply() leaves that as is.
    # The port is the exception: a session's shell inherits the rest but not
    # the port, so the manifest's port is read again for the bind below.
    try:
        instance_manifest.apply()
        manifest_port = instance_manifest.pinned_port()
    except instance_manifest.InstanceManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # After the manifest, which can move the home and with it the config file.
    missing = config.missing_config_error()
    if missing is not None:
        print(f"error: {missing}", file=sys.stderr)
        return NO_CONFIG_EXIT
    # The shared Dolt server is a person's process, not this daemon's
    # (claunch-tma4m: two daemons owning it would make ownership depend on
    # start order). So when a board reads through that server and it is not
    # ours, the daemon refuses to start rather than reading boards through a
    # stranger's process. A port held by somebody else is treated as worse
    # than a port held by nobody -- an orphaned `dolt sql-server` held 3308
    # for 3h19m with its config directory deleted, and neither `ss` nor
    # `lsof` could name it. Every board embedded means this refuses nothing
    # and says nothing: that is the normal state until the migration.
    refusal = beads_service.startup_refusal(_board_beads_dirs())
    if refusal is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return SHARED_SERVER_EXIT
    # No session's identity in the daemon's own environment, whatever shell
    # started it (claunch-2yiij): spawn_daemon removes it on the way, and
    # this covers every start that did not go through it (a daemon run by
    # hand, a predecessor on older code). After the manifest, which can move
    # the launcher home the profile-home check is measured against.
    scrubbed = session_env.scrub_in_place()
    # One process, many sessions from here on (claunch-2tt2r.1): an MCP call
    # forwarded to this daemon reads its caller from the request, and an
    # unbound read inside a call raises instead of answering the daemon's own
    # environment (request_context).
    from .. import request_context
    request_context.set_mode(request_context.DAEMON)
    # Nor its directory (claunch-2yiij.1): spawn_daemon starts the daemon in
    # daemon_client.daemon_cwd(), and a start that did not go through it is
    # moved there before anything reads os.getcwd().
    try:
        os.chdir(daemon_client.daemon_cwd())
    except OSError:
        pass
    dump_path = _register_stack_dump()
    _setup_logging(args.foreground)
    if dump_path is not None:
        log.info("SIGUSR1 writes every thread's stack to %s (kill -USR1 %d)",
                 dump_path, os.getpid())
    elif _stack_dump_problem:
        log.warning("%s", _stack_dump_problem)
    if scrubbed:
        log.info("removed session variables from the daemon environment: %s",
                 ", ".join(scrubbed))
    # Already raised above, before anything opened a file; this only records it.
    note = open_files.describe(open_file_limit)
    if note:
        log.info("%s", note)

    lock = runtime_state.SingletonLock()
    if not _acquire_with_grace(lock):
        log.info(
            "another daemon holds the lock (already serving, or a predecessor "
            "did not exit in time); exiting"
        )
        return 0
    # This daemon now starts and stops the routing shims; no other process
    # does (routing.own_lifecycle, claunch-19liw.2.3). After the lock, so a
    # daemon that lost the race never starts one.
    routing.own_lifecycle()
    _pin_cflow2_package()

    cfg = store.daemon_config()
    host = str(cfg["host"])
    port = int(cfg["port"])
    if paths.instance():
        # Named instances share the config file with the default daemon, so
        # its fixed port would collide. They bind an ephemeral port instead
        # (their daemon.json is the discovery channel) unless one is pinned.
        port = int(
            os.environ.get("CLAUNCH_DAEMON_PORT") or successor_port or manifest_port or 0
        )
        log.info("daemon instance %r (state: %s)", paths.instance(), paths.daemon_dir())
    bound: dict = {}
    # What _serve decided the successor must carry beyond "restart me"
    # (today: a profiled boot, claunch-1owdq). Filled by _serve itself, read
    # after the app and the loop are gone.
    plan: dict = {}
    # asyncio.run() would release nothing until its close() has joined the
    # default executor's threads — and one of those may be sitting in a
    # subprocess.run() that cannot end until a *successor* daemon answers
    # (the cflow RestartClock running tools/restart_live.ps1, which calls
    # `claunch daemon restart`). Holding the singleton lock through that
    # join is a deadlock: the successor waits for the lock, the lock waits
    # for the executor, the executor waits for the successor (2026-09-11,
    # broken only by asyncio's 300s THREAD_JOIN_TIMEOUT). So the loop is
    # driven by hand: serve, release the lock, spawn the successor if one
    # was asked for, and only then tear the loop down.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        try:
            code = loop.run_until_complete(_serve(host, port, cfg, bound, plan))
        except KeyboardInterrupt:
            code = 0
        finally:
            lock.release()
        if code == RESTART_CODE:
            log.info("spawning successor daemon")
            daemon_client.spawn_daemon(
                _successor_env(bound.get("port")), reason="successor after restart",
                profiling=bool(plan.get("profiling")),
            )
            code = 0
    finally:
        _close_loop(loop)
    return code


def _close_loop(loop: asyncio.AbstractEventLoop) -> None:
    """asyncio.run()'s teardown minus the executor join.

    Pending tasks are cancelled and async generators finalised as
    ``asyncio.run`` does. The default executor is *not* awaited: a worker
    still blocked in a subprocess (see ``main``) would hold this process
    for as long as that subprocess lives, and the interpreter's own exit
    joins those threads anyway. Nothing is lost by not waiting here — the
    lock is already free and the successor already spawned.
    """
    try:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(
                asyncio.gather(*pending, return_exceptions=True)
            )
        loop.run_until_complete(loop.shutdown_asyncgens())
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def _successor_env(actual_port: Optional[int]) -> Optional[dict]:
    """The environment for the successor, or ``None`` to inherit ours.

    Its one job is pinning the successor to the port this daemon was
    serving on. Only named instances need it, and only they are affected:
    the default daemon's port is fixed in the config, so its successor
    rebinds the same one anyway, while an instance binds an ephemeral port
    and would come back somewhere else. That matters because the thing most
    likely to have asked for the restart is a browser on this address — a
    successor that moves is one the page cannot follow. An explicitly
    pinned port (``CLAUNCH_DAEMON_PORT`` already set) is left as it is.

    Returned as a copy rather than set on ``os.environ``: a variable poked
    into this process on the way out is still there for everything else
    sharing it, which in a test run is every later test. And carried in
    :data:`SUCCESSOR_PORT_ENV`, which the successor removes as it starts,
    rather than in ``CLAUNCH_DAEMON_PORT``, which would stay in the
    successor's environment and pass to its sessions.
    """
    if not actual_port or not paths.instance():
        return None
    if os.environ.get("CLAUNCH_DAEMON_PORT"):
        return None
    return {**os.environ, SUCCESSOR_PORT_ENV: str(actual_port)}


#: Seconds the exiting daemon gives a background worker before it ends the
#: process itself.
#:
#: ``_close_loop`` deliberately does not join the default executor, but the
#: interpreter's own exit joins every non-daemon executor thread -- and a
#: ``pools.background`` worker still inside a zvec/RocksDB call in disk I/O
#: holds that join. On 2026-11-12 the outgoing daemon was still alive five
#: minutes after its teardown line, its successor already serving, with one
#: ``background_3`` thread in D state and the main thread waiting
#: (claunch-4rie4; the same symptom as claunch-daemon-restart-leftover-
#: process-6n18k).
EXIT_GRACE = 15.0

#: Thread-name prefixes whose work can outlive the teardown. The pools prefix
#: their workers (``background_…``); idle executor threads everywhere else
#: end promptly once the interpreter sends them their sentinel, so only these
#: are waited for.
EXIT_WAIT_PREFIXES = ("background",)


def _lingering_threads() -> list:
    """Non-daemon pool threads still running after the teardown."""
    return [
        thread for thread in threading.enumerate()
        if thread is not threading.main_thread()
        and not thread.daemon
        and thread.name.startswith(EXIT_WAIT_PREFIXES)
    ]


def finish_process(code: int, *, grace: float = EXIT_GRACE) -> None:
    """End the process once the teardown is done, without joining executors.

    Only the real entrypoint calls this: tests run :func:`main` in-process and
    must keep their interpreter. Waiting here is bounded because unbounded is
    what this exists to stop; when the grace runs out the threads that
    outlasted it are named in the log with their stacks (the stacks are what
    says which call held them -- py-spy needs a privilege this daemon does not
    have), the logging handlers are flushed, and the process ends itself.
    Nothing that matters is skipped: the singleton lock is already released,
    ``daemon.json`` removed and the successor spawned before ``main`` returns.
    """
    linger = _lingering_threads()
    if linger:
        deadline = time.monotonic() + grace
        while linger and (remaining := deadline - time.monotonic()) > 0:
            linger[0].join(min(0.5, remaining))
            linger = _lingering_threads()
    if linger:
        log.warning(
            "exit: %d thread(s) still running after teardown (%s); ending the process",
            len(linger), ", ".join(sorted({thread.name for thread in linger})),
        )
        try:
            faulthandler.dump_traceback(all_threads=True)
        except Exception:  # noqa: BLE001 -- a dump must never block the exit
            pass
    _stop_logging()
    logging.shutdown()
    os._exit(code)


if __name__ == "__main__":
    finish_process(main())
