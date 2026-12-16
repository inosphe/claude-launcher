"""The daemon clock of cflow v2 runs (``docs/cflow-v2.md`` sections 4, 6.4, 7, 8).

One periodic loop over the v2 run slots (``<cwd>/.cflow2/runs/<scope>``) in
the directories the daemon's live sessions stand in -- the scope is the
session name, as for v1 -- whose driver is one of this daemon's sessions
(:meth:`Cflow2Clock.owns`: another daemon's run in the same directory, or one
whose driver ended, is not touched; a run started outside any session carries a
driver marker and is ticked while it is live, :meth:`Cflow2Clock._drives`),
that does what no agent call does:

* **waits**: :func:`..cflow2.runtime.wait_tick` with :func:`run_probe` (its
  own process group, run values only through the environment; probes run
  outside the run lock and the runtime applies their results under it), so time/probe waits, timeouts and loop pauses fire without the driver
  calling ``flow_status``;
* **monitors**: :func:`..cflow2.runtime.monitors_tick` (``always`` probes on
  their ``every``, ``within`` deadlines over the journal); ``halt`` stops the
  run (``waiting_approval``/``monitor_violation``), ``notify`` and ``halt``
  are typed into the owning session the way the v1 timer clock delivers its
  notices (``session.queue_delivery``), ``record`` is the journal entry;
* **dispatch**: queued ``session`` delegations become child sessions
  (:func:`.cflow2_exec.spawn_session`); a delegation an old run left on the
  removed ``headless`` executor is rerouted to its next executor;
* **budgets**: ``budget.seconds`` of ``subagent``/``session`` delegations:
  the delegation ends ``timeout`` and the driver (and a child session) is
  told to stop;
* **asks**: :func:`..cflow2.asks.tick` -- a task's ``ask`` whose group
  timed out moves to the next ``from`` group, and every ask waiting for a
  group is routed (roster read, question delivered as a mesh ``decide``
  message); an ask that fell to a person or to the driver is typed into the
  owning session once;
* **children**: a ``session`` delegation whose child exited without
  submitting fails; one whose child wrote the receipt file (no MCP route) is
  submitted from it;
* **triggers**: every slot's recorded ``triggers:`` are claimed once
  (:func:`..cflow2.runtime.claim_triggers`) during the pass and performed
  after it on the event loop, one at a time and each bounded
  (:func:`.cflow2_triggers.perform_bounded`), then journalled
  (:func:`..cflow2.runtime.complete_trigger`, which removes the record).
  A landing request (:func:`.cflow2_triggers.is_landing`) also tells the
  driver where it was queued or why it was skipped (:func:`landing_block`).
  A trigger whose failure a later pass can measure differently answers
  :class:`.cflow2_triggers.Retry` and is performed again
  (:data:`TRIGGER_DEFER_ATTEMPTS` x :data:`TRIGGER_DEFER_EVERY`) before it is
  skipped with that reason.
  Delivery is at least once: a claim is marked with this clock's boot, and
  one left by an earlier boot (a restart or a stop between claim and
  completion) or older than :data:`..cflow2.runtime.TRIGGER_CLAIM_STALE` is
  released (``trigger_requeued``) and performed again;
* **rounds**: a finished run of a ``recur: {auto: true}`` definition whose
  next round is requested is started again (:func:`..cflow2.runtime.start_next_round`)
  and the driver is told;
* **restarts**: an active task with ``restart:`` has its command claimed once
  per visit (:func:`..cflow2.runtime.claim_restarts`) and run after the pass
  in a worker thread with the driver's ``CLAUNCH_SESSION`` and its daemon
  instance, never this daemon's own identity variables (v1's
  :meth:`.cflow_clock.RestartClock._execute`), its result recorded with
  :func:`..cflow2.runtime.complete_restart`;
* **wake-up**: a pass that moved a run on its own (a wait passed or timed
  out, a held choice's window opened), or that finds a delegation closed
  since the last pass by somebody other than the driver (a child
  session, a receipt -- claunch-feve0), tells the driver
  when the run now waits on it (a task, or an agent's choice);
* **watch**: collection ``watch:`` probes that are due
  (:func:`..cflow2.runtime.watch_due`) run like a wait probe, with
  :data:`WATCH_TIMEOUT`; the exit code is applied by
  :func:`..cflow2.runtime.watch_apply` (a timed-out probe skips that round);
* **side runs**: a session that exited (any reason but a pause) has its live
  side runs (slots ``<session>+<side>``, doc 2.9) aborted on the next pass
  (:meth:`Cflow2Clock.session_exited` records, :meth:`Cflow2Clock.end_sides`
  aborts through :func:`..cflow2.runtime.abort_sides`). A session that is
  back by then (redefine, respawn) keeps them; a daemon restart is no exit.

Every tick also writes the dispatch heartbeat
(:func:`..cflow2.executors.write_heartbeat`) listing the directories it
scans, which is how a runtime running in another process (the agent's MCP
server, the CLI) knows a queued delegation will be served instead of falling
back (:func:`..cflow2.executors.available`). In this process the clock also
registers a dispatcher (:func:`..cflow2.executors.register`) that leaves the
delegation queued for the next tick.

Switched by ``daemon.cflow2_clock`` (default on); without it nothing here
runs, no heartbeat is written, and v2 delegations fall back at once.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
import uuid
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .. import atomic, store
from ..cflow2 import asks, executors, ir, runtime
from ..cflow2 import resources as cresources
from ..cflow2 import store as cstore
from . import actors, cflow2_exec, cflow2_triggers, instance_manifest, paths, pools, session_fault, tree_requests
from .session import STATUS_IDLE, delivery_wake

log = logging.getLogger("claunch.daemon.cflow2")

DEFAULT_POLL = 10.0
#: How many directories besides the sessions' own the clock keeps scanning
#: (claunch-gwxi6): a slot started from a shell that ``cd``-ed into another
#: checkout is announced with ``POST /api/cflow2/slot``. The bound keeps an
#: announcement from growing the pass without limit; a directory is dropped
#: once it holds no slot.
MAX_EXTRA_CWDS = 64
#: Where the clock writes those directories down, in the daemon's own state
#: directory, so a restart takes them up again. A separate file from the
#: heartbeat (:data:`..cflow2.executors.HEARTBEAT_FILE`): a normal shutdown
#: clears the heartbeat, and the restart is the path this store exists for.
CWDS_STORE = "cflow2-cwds.json"


def _cwds_store() -> Path:
    return paths.daemon_dir() / CWDS_STORE

#: A trigger that answered :class:`.cflow2_triggers.Retry` -- the receiver's
#: queue declared and not live (a leader between rounds, measured 62-75 s on
#: s29), or an input that could not be read this pass (the issue board held by
#: another writer) -- is performed again this many times, this many seconds
#: apart, before it is skipped as before (claunch-5dvvn, claunch-az237.6,
#: claunch-bog3f). 6 x 30 s covers the recur gap (60 s minimum) plus the next
#: run's start with room, and the board locks measured so far (< 1 min).
TRIGGER_DEFER_ATTEMPTS = 6
TRIGGER_DEFER_EVERY = 30.0
#: The in-memory attempt count a deferred trigger carries between pushes;
#: never written to the run.
DEFERRED_KEY = "_deferred_attempts"

#: How long a run still waiting on its driver (an unreported task, an agent
#: choose nobody picked) waits before it is told ONE more time, in seconds. A
#: choose has no wait to fire, so without this the run is silent from its
#: entry until a daemon restart's resume nudge -- the s1308 seven-hour stuck
#: (claunch-slia4.1). The nudge is owed once per wait: the same wait is never
#: repeated, and a different one (a task reported, a choose picked) gets its
#: own single nudge (claunch-3sen5). Configurable as
#: ``cflow2_renudge_interval`` (store.DAEMON_DEFAULTS); 0 or less disables the
#: re-nudge.
DEFAULT_RENUDGE_INTERVAL = 600.0

#: How long a run may wait on its driver without a single ``/mcp`` call from
#: that session before its person is told once (claunch-5qb5u), in seconds.
#: A typed notice arriving proves the terminal got the text, not that the
#: driver can answer: in the s7458 stall the re-nudges landed and the
#: harness's MCP connection was broken for 7h25m. The clock reads
#: ``Endpoint.mcp_idle_seconds``; None (this daemon holds no MCP session for
#: the driver) counts as stale once the wait itself has stood this long. One
#: card per wait, never repeated -- the re-nudge cost decision
#: (claunch-3sen5) stays as it is. A module constant so a test can patch it.
MCP_LIVENESS_AFTER = 900.0

#: Kept for the clock's own bookkeeping only (claunch-0d6c2): the parent
#: notice moved to :mod:`session_state`, whose one threshold is
#: ``session_stall_after`` (900 s, or the child's ``to_parent.stalled.after``).
#: The old ``cflow2_child_stall`` / ``cflow2_child_stall_after`` keys are no
#: longer read (the daemon warns at boot).
DEFAULT_CHILD_STALL_AFTER = 1200.0

#: How long a landing request may stand unanswered before the person at the
#: driver's session is told, in seconds (claunch-az237.20). The wait itself no
#: longer has a cap, so the person is what bounds it: they hear once the wait
#: has stood this long, and again every :data:`LANDING_NOTIFY_EVERY` while the
#: same request stands. The run is not stopped for it -- the card names what
#: is waiting and what the person may do.
LANDING_NOTIFY_AFTER = 1800.0
LANDING_NOTIFY_EVERY = 7200.0
#: Seconds between two runs of that check for one slot (claunch-az237.20). It
#: reads the state file and runs before the quiet check, so a pass polls many
#: slots: 60 s is finer than the 30-minute threshold needs and spares the reads.
LANDING_CHECK_EVERY = 60.0
#: The node labels a landing wait stands on: ``landing-watch`` from
#: claunch-az237.20 on, ``await-landing``'s own wait in runs started before it.
LANDING_WAIT_LABELS = ("landing-watch", "await-landing")
#: The segments an instance's node id is read in (``round/land/x.try.0/y``):
#: a landing wait is recognised from its id, never from the chart -- the chart
#: is megabytes and this runs for every owned slot on every pass.
_NODE_SEG = re.compile(r"[/.]")
#: The file under the daemon directory that keeps the re-nudge records across
#: a daemon restart (claunch-trh9f.5): without it every restart forgot which
#: wait already had its one nudge and told the same wait again.
RENUDGE_STORE = "cflow2_renudge.json"
#: Records older than this (seconds since the slot's last nudge or wait start)
#: are dropped when the file is read: a slot whose run ended is cleared at
#: once by :meth:`Cflow2Clock.tick_slot`, and this only catches what that
#: never reached (a run directory removed while the daemon was down).
RENUDGE_STORE_TTL = 7 * 24 * 3600.0
#: Running fork-mode calls one driver session holds at once, the pool
#: ``quick_fork:<session>`` (docs 2.17.1, DECISION A).
FORK_POOL_CAPACITY = 3
#: Seconds a fork-mode call waits for a place in that pool by default
#: (``daemon.cflow2_fork_queue_max``).
DEFAULT_FORK_QUEUE_MAX = 600

#: Seconds a fork-mode call may stand on a live copy before the clock stops
#: the copy and runs the callee inline (``daemon.cflow2_fork_callee_max``,
#: claunch-i4fne); 0 or less disables the cap. The copy is stopped first and
#: the driver moves to the calling run only once the copy is gone, so the
#: callee never has two writers.
DEFAULT_FORK_CALLEE_MAX = 1800.0

#: Seconds a stopped fork copy may stay alive before the clock gives up on
#: stopping it: no fallback then (the callee would have two writers), and
#: the driver is told once that the copy must be killed by hand.
CALLEE_STOP_GRACE = 300.0

#: Seconds the callee's journal must be silent after its last
#: ``driver_mcp_stale`` event before the parent treats the copy as unable to
#: drive it and falls back early (claunch-i4fne). The marker itself is
#: written once the callee has waited on its driver for
#: :data:`MCP_LIVENESS_AFTER`; this grace only rules out a momentary stutter.
DRIVER_STALE_GRACE = 60.0

#: Who the journal names when a session's own ending finished its run: the
#: last question of a round was answered by ending the session, not by
#: picking an option, and the record has to say which.
EXIT_BY = "session-exit"


def _epoch(ts: Any) -> Optional[float]:
    """A journal ``ts`` (ISO string, or an epoch a test wrote) as seconds."""
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(ts)).timestamp()
    except (TypeError, ValueError):
        return None


Notice = Tuple[str, str, str]  # (cwd, session name, text)


def exit_block(session: str, run_id: str, ask: str) -> str:
    """The record left in a session that was ended at an end gate.

    Its counterpart is the v1 clock's ``end_block``: an ending a future reader
    can find in the transcript itself, whichever viewer or restart looks at
    it. This one is written after the process is gone, so it says so.
    """
    return "\n".join([
        "---",
        "# claunch: session ended at an end gate -- machine-generated, not typed by the user",
        f"session: {session}",
        f"run: {run_id}",
        f"ask: {ask} (closed cancelled)",
        f"outcome: the session was ended while its run asked whether to end; the run "
        f"is finished ({EXIT_BY}) and its branch and issues are left for the leader "
        f"to integrate",
        f"resume: `claunch respawn {session}`",
        "---",
        "",
    ])


def thread_stacks() -> str:
    """Every thread's current stack, named, as text (claunch-2ybw3.14).

    ``sys._current_frames`` reads them from inside the process; py-spy cannot
    attach to this free-threaded daemon, and its ``/proc`` entries do not show
    user-space stacks.
    """
    names = {t.ident: t.name for t in threading.enumerate()}
    out: List[str] = []
    for ident, frame in sorted(sys._current_frames().items(),
                               key=lambda item: names.get(item[0], "")):
        out.append(f"--- thread {names.get(ident, '?')} ({ident})")
        out.extend(line.rstrip("\n") for line in traceback.format_stack(frame))
    return "\n".join(out)


def _resolve(cwd: str) -> str:
    try:
        return str(Path(cwd).resolve())
    except OSError:
        return str(cwd)


#: How often the heartbeat is rewritten while a pass is in progress (doc:
#: executors.HEARTBEAT_STALE is 90s; a pass blocked on a probe or a spawn
#: call must not let it go stale).
HEARTBEAT_EVERY = 20.0
#: A directory written within this many nanoseconds of the stat may still be
#: written in the same mtime tick, so its cached listing or marker is not
#: trusted (:meth:`Cflow2Clock._scopes`, :meth:`Cflow2Clock._marker`).
_RACY_NS = 2_000_000_000
#: A pass that has made no progress (no slot, probe or spawn started) for
#: this long is stuck: the heartbeat stops so delegations fall back.
PROGRESS_MAX = 600.0
#: A pass handed to the background pool that has not started after this long
#: was never scheduled (every pool thread is held by other work): the
#: heartbeat stops as for a stuck pass, so delegations fall back instead of
#: waiting on a clock that is not running (claunch-2ybw3.14 -- three stalls on
#: 2026-11-23 where the heartbeat, written through the same pool, simply
#: stopped). The poll is 10 s, so this is six missed passes.
SCHEDULE_MAX = 60.0
#: How long a lost spawn's child is looked for after its delegation was
#: rerouted (the spawn call timed out at 120s; the daemon may finish later).
LOST_WATCH = 900.0
#: A child receipt that is not a complete ``{"outcome": ...}`` document is
#: left alone this long (it may still be being written) before it is
#: submitted anyway for validation to refuse.
RECEIPT_SETTLE = 30.0
#: Seconds a held driver's quiescent slot goes without a full pass when its
#: files have not changed (:meth:`Cflow2Clock._still_quiet`): a safety net
#: for a move :func:`..cflow2.runtime.quiet_until` does not know about. Each
#: slot's interval falls in the upper half of this (:func:`_recheck_after`).
HELD_RECHECK = 600.0


def _recheck_after(cwd: str, scope: str) -> float:
    """How long a quiet slot goes without a full pass: :data:`HELD_RECHECK`
    scaled into its upper half by a hash of the slot. Every slot is noted
    quiet on the same first pass, so one fixed interval made them all come
    due on the same later pass -- a 6-8 s pass every ten minutes in the
    live-tree replay (claunch-lrt95.8.1)."""
    spread = zlib.crc32(f"{cwd}\0{scope}".encode("utf-8")) % 1000 / 2000.0
    return HELD_RECHECK * (0.5 + spread)
#: Seconds between revalidations of the machine's resource table
#: (:meth:`Cflow2Clock.resources_pass`): a holder whose run no longer holds
#: its key -- the slot removed, the run ended without a pass of its own --
#: is dropped within this.
RESOURCE_RECHECK = 60.0
#: Probe wall clock.
PROBE_TIMEOUT = 60.0
#: A collection watch probe's wall clock (docs 2.7, watch).
WATCH_TIMEOUT = 30.0
#: The exit code :func:`run_probe` gives a probe it killed on timeout.
PROBE_TIMED_OUT = 124
#: The output :func:`run_probe` gives with :data:`PROBE_TIMED_OUT`: a probe
#: that itself exits 124 is told apart from one that was killed.
PROBE_TIMED_OUT_TEXT = "probe timed out"


def run_probe(probe: Any, cwd: str, timeout: float = PROBE_TIMEOUT,
              env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    """Run a wait or monitor probe: ``(exit code, output)``.

    The probe text is run as written; run values reach it only through
    ``env`` (the runtime's ``CFLOW_IN_*``/``CFLOW_DATA_*`` variables, added
    to the daemon's environment less its instance identity --
    :func:`.instance_manifest.engine_env`), never by being pasted into the
    command.
    The command runs in its own process group, killed whole on timeout
    (exit 124). Exit codes are returned as they are; what 0, 1 and others
    mean is the runtime's (doc 2.3, wait).
    """
    import subprocess
    import sys

    # The process environment without the daemon's instance identity, with
    # the session's instance given back (claunch-7iub9; this daemon's, the
    # driver's own since the clock only ticks its sessions' runs).
    full_env = instance_manifest.engine_env(dict(os.environ), paths.instance(), cwd)  # mcp-env: process-global the daemon clock's own engine environment
    if env:
        full_env.update({str(k): str(v) for k, v in env.items()})
    cmd = runtime.expand_argv(probe, full_env) if isinstance(probe, list) else str(probe)
    cmd, shell = runtime.shell_command(cmd)
    kwargs: Dict[str, Any] = {}
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, shell=shell, cwd=cwd, env=full_env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, **kwargs)
    except OSError as exc:
        return 127, str(exc)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        cflow2_exec.kill_tree(proc.pid)
        with contextlib.suppress(OSError, ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.communicate(timeout=5)
        return PROBE_TIMED_OUT, PROBE_TIMED_OUT_TEXT
    return proc.returncode, out or ""



def _name(scope: str) -> str:
    """A notice's recipient for a slot of this daemon with no recorded driver:
    the slot as the session manager names it (``s15`` for ``s15@main``; a side
    slot ``s15+stack``, which :meth:`Cflow2Clock._deliver` reads as ``s15``)."""
    return cstore.own_name(scope) or scope

class Cflow2Clock:
    def __init__(
        self,
        manager: Any,
        *,
        poll: Optional[float] = None,
        spawn: Optional[Callable[[str, Dict[str, Any]], str]] = None,
        probe_runner: Optional[Callable[..., Any]] = run_probe,
        heartbeat: bool = True,
        threaded: bool = True,
        ask_pool: Optional[Callable[..., Any]] = None,
        ask_deliver: Optional[Callable[..., Any]] = None,
        find_child: Optional[cflow2_exec.FindChild] = None,
        kill_child: Optional[Callable[[str, str], Any]] = None,
        facts_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
        restart_runner: Optional[Callable[[str, Dict[str, Any], str], Dict[str, Any]]] = None,
        platform: Optional[str] = None,
        mesh: Any = None,
        renudge_interval: Optional[float] = None,
        fork: Optional[Callable[[str, Dict[str, Any]], str]] = None,
        context_left: Optional[Callable[[Any], Tuple[Optional[int], str]]] = None,
        fork_min_context: Optional[int] = None,
        renudge_store: Optional[Path] = None,
        mcp_idle: Optional[Callable[[str], Optional[float]]] = None,
        child_stall_after: Optional[float] = None,
        stall_labels: Optional[Callable[[str, str], Sequence[str]]] = None,
    ) -> None:
        self.manager = manager
        #: The mesh manager a landing request's leader fallback reads
        #: (:mod:`.landing_route`); None leaves a request with no leader step.
        self.mesh = mesh
        self.poll = float(poll if poll is not None else DEFAULT_POLL)
        self.spawn = spawn or cflow2_exec.default_spawn
        #: ``(driver, body) -> copy name`` for a ``fork`` delegation, and the
        #: reading its gate takes (tests stub both; None is the daemon's
        #: quick-fork route and the transcript's context size).
        self.fork = fork or cflow2_exec.default_quick_fork
        self.context_left = context_left or cflow2_exec.context_left
        #: Tokens a fork needs left before the driver's auto-compact (None:
        #: ``cflow2_fork_min_context`` from the daemon config, else
        #: :data:`.cflow2_exec.FORK_MIN_CONTEXT`).
        self.fork_min_context = fork_min_context
        self.probe_runner = probe_runner
        self.heartbeat = heartbeat
        self.threaded = threaded
        #: Roster reader and question delivery for asks (tests stub them;
        #: ``None`` is the mesh through this daemon's API -- :meth:`scan`
        #: runs in a worker thread, so the HTTP call does not block the loop).
        self.ask_pool = ask_pool
        self.ask_deliver = ask_deliver
        #: ``(parent, marker) -> child name``: a child created for a session
        #: delegation, recognised by the marker line of its task.
        self.find_child = find_child or self._find_child
        #: ``(parent, child)``: end a child through the daemon's kill path.
        self.kill_child = kill_child or default_kill_child
        #: ``(cwd, session) -> $facts`` for trigger pushes (tests stub it;
        #: None measures git and the board, :func:`.cflow2_triggers.measure_facts`).
        self.facts_fn = facts_fn
        #: ``(cwd, action, session) -> {exit_code, output}`` runs a claimed
        #: restart command (tests stub it; None is v1's RestartClock._execute).
        self.restart_runner = restart_runner
        #: Host platform for a restart's command (None: platform.system()).
        self.platform = platform
        #: Restarts claimed during a pass, run after it: ``(cwd, scope, action)``.
        self.restarts: List[Tuple[str, str, Dict[str, Any]]] = []
        #: Identifies this daemon process on a claimed delegation; a session
        #: spawn record carrying another boot was interrupted by a restart.
        self.boot = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        #: When this boot began: a parked wait entered before it is ended
        #: once (runtime.wake_parked, claunch-2ybw3.3).
        self.boot_at = time.time()
        #: Set by :meth:`shutdown`: no new claim or spawn starts.
        self.stop = threading.Event()
        self.results: List[Dict[str, Any]] = []
        #: Directories a run was started in through this process's runtime
        #: (the in-process dispatcher saw it) without a session standing there,
        #: and the ones announced with ``POST /api/cflow2/slot``.
        self.extra_cwds: Set[str] = set()
        #: Directories dropped from that set (their slots went away): their
        #: open gate rows are closed on the next comparison (claunch-gwxi6).
        self._dropped_cwds: Set[str] = set()
        self._lock = threading.Lock()
        self._task: Optional[asyncio.Task] = None
        #: The heartbeat runs on its own thread, not the shared background
        #: pool: a full pool must not silence it (nor keep it going -- see
        #: :meth:`stalled`).
        self._beat_thread: Optional[threading.Thread] = None
        self._wake: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._cwds: List[str] = []
        self._scanning = False
        self._progress = 0.0
        self._last_beat = 0.0
        #: When :meth:`_run` handed the current pass to the background pool;
        #: 0 once the pass has started (or none is waiting).
        self._submitted = 0.0
        #: The stall :meth:`watch` last logged, so one stall logs once.
        self._stall_logged: Optional[Tuple[float, float]] = None
        #: Triggers claimed during a pass, performed after it:
        #: ``(cwd, scope, trigger record, driver)``; driver None is looked
        #: up when the trigger is performed.
        self.claimed: List[Tuple[str, str, Dict[str, Any], Optional[str]]] = []
        #: ``(cwd, scope, trigger id)`` claimed and not completed yet, so a
        #: stale re-claim of one still waiting here is not performed twice.
        self._pending_triggers: Set[Tuple[str, str, str]] = set()
        #: Triggers that answered :class:`.cflow2_triggers.Retry` -- the
        #: receiver's queue declared and not live, or an input (the issue
        #: board) unreadable this pass -- waiting to be performed again:
        #: ``(cwd, scope, trigger id)`` -> ``(attempts so far, due at
        #: (time.monotonic), trigger record, driver)``. They stay in
        #: :attr:`_pending_triggers` meanwhile, so a re-claim does not run them
        #: twice; a daemon that stops drops this and the next boot performs
        #: the claimed record again (docs 2.8, at least once).
        self._deferred_triggers: Dict[Tuple[str, str, str],
                                      Tuple[int, float, Dict[str, Any], Optional[str]]] = {}
        #: ``(session, cwd)`` of exits heard since the last pass: their side
        #: runs are aborted by :meth:`end_sides` (filled on the loop by
        #: :meth:`session_exited`, drained in the scan thread).
        #: ``(name, cwd, failed)`` per exit; ``failed`` is a record that ended
        #: without anyone asking (``failed_at``).
        self._exits: "collections.deque[Tuple[str, str, bool]]" = collections.deque()
        # mesh deliveries waiting to be offered to their session's waits
        # (claunch-az237.16): (session name, [{id, from, type}])
        self._deliveries: "collections.deque[Tuple[str, List[Dict[str, Any]]]]" = \
            collections.deque()
        #: ``(cwd, scope) -> {delegation id}`` open at the end of the last pass,
        #: excluding subagent delegations (their driver submits them itself,
        #: so it is awake). A delegation that was open and is now closed was
        #: finished by somebody else -- a child session, a receipt this
        #: clock submitted -- and nothing else tells the
        #: driver its run moved (claunch-feve0). In memory only: a restart
        #: forgets it, and the resume nudge covers what moved while down.
        self._open_delegations: Dict[Tuple[str, str], Set[str]] = {}
        #: ``(cwd, scope) -> how many tree-write violations the person has
        #: been shown`` (claunch-fnu6g D4). In memory only: after a restart
        #: the newest record is shown once more.
        self._tree_told: Dict[Tuple[str, str], int] = {}
        #: Seconds between re-nudges of a run still waiting on its driver
        #: (None: ``cflow2_renudge_interval`` from the daemon config).
        self.renudge_interval = renudge_interval
        #: ``(cwd, scope) -> when the driver was last told (or the wait began
        #: and the first interval started)``. Kept with the two records below
        #: in :attr:`renudge_store` when one is given, so a daemon restart
        #: does not tell the same wait again (claunch-trh9f.5: 24 hours of
        #: run-moved nudges cost 537M tokens on one host, most of them the
        #: same waits retold after each of the day's restarts).
        self._driver_nudged: Dict[Tuple[str, str], float] = {}
        #: ``(cwd, scope) -> the wait (``_wait_identity``) that already had its
        #: one re-nudge``. The same wait is never told twice; a different one
        #: clears this and earns its own single nudge (claunch-3sen5).
        self._driver_nudge_done: Dict[Tuple[str, str], Tuple[str, ...]] = {}
        #: ``(cwd, scope) -> (wait labels, state mark, step)`` of the last
        #: re-nudge, for the backoff (claunch-2ybw3.7): the next wait of the
        #: same nodes in the same state waits one step longer.
        self._renudge_step: Dict[Tuple[str, str], Tuple[Tuple[str, ...], str, int]] = {}
        #: Seconds a driver sits idle at one wait before the run wait is
        #: recorded as past the threshold (None: ``session_stall_after`` from
        #: the daemon config, claunch-0d6c2; the parent notice is sent by
        #: :mod:`session_state`).
        self.child_stall_after = child_stall_after
        #: ``(cwd, issue) -> the issue's board labels``, read once right
        #: before a child-stalled notice goes out (None: ``claunch beads
        #: show`` in ``cwd``; tests stub it).
        self.stall_labels = stall_labels or _board_labels
        #: ``(cwd, scope) -> {"wait", "since", "told", "restored"}`` for the
        #: child-stalled notice: the wait (:func:`_stall_identity`), when its
        #: driver went idle at it (None: busy now), whether this wait was
        #: settled (told, or skipped for good), and whether the record came
        #: from :attr:`renudge_store` and has not been seen since. Kept in the
        #: same file as the re-nudge records, so a restart measures on.
        self._child_stalls: Dict[Tuple[str, str], Dict[str, Any]] = {}
        #: Where the three re-nudge records live across restarts (None: in
        #: memory only -- tests, and a clock built without a daemon home).
        self.renudge_store = renudge_store
        #: ``(session) -> seconds since that session's last /mcp call, or
        #: None`` for the MCP liveness signal (claunch-5qb5u); None disables
        #: it (a clock built without an endpoint: tests stub it).
        self.mcp_idle = mcp_idle
        #: ``(cwd, scope) -> (wait identity, when that wait was first seen)``
        #: for the MCP liveness signal. A new wait restarts the count.
        self._mcp_since: Dict[Tuple[str, str], Tuple[Tuple[str, ...], float]] = {}
        #: ``(cwd, scope) -> the wait (``_wait_identity``) whose person was
        #: already told the driver's MCP looks dead. One card per wait.
        self._mcp_told: Dict[Tuple[str, str], Tuple[str, ...]] = {}
        #: ``(cwd, name, why, detail)`` of notices that did not reach their
        #: driver, waiting for the scan thread to write them into the journal
        #: (claunch-5qb5u). Filled by :meth:`_deliver`, which also runs on the
        #: event loop.
        self._delivery_failures: "collections.deque[Tuple[str, str, str, Optional[str]]]" = \
            collections.deque()
        #: The serialised records last written, so a pass that changed
        #: nothing writes nothing.
        self._renudge_saved: Optional[str] = None
        self._load_renudge()
        #: ``(cwd, scope) -> the batch windows already announced`` -- each a
        #: ``(choice instance, option, oldest arrival)`` whose window opened
        #: while the driver had not picked it (claunch-1brxe). In memory
        #: only, like the nudge records.
        self._batch_told: Dict[Tuple[str, str], frozenset] = {}
        #: ``(cwd, scope) -> {"since": when the landing wait was first seen,
        #: "last": when its person was last told}`` (claunch-az237.20). The
        #: wait has no cap now, so the card is what keeps the person informed.
        #: In memory only: a restart delays a card, never repeats one early.
        self._landing_notified: Dict[Tuple[str, str], Dict[str, Optional[float]]] = {}
        #: ``(cwd, scope) -> monotonic time the landing-wait card check last ran``
        #: (claunch-az237.20): that check reads the state file and runs before
        #: the quiet check, so it is spaced by :data:`LANDING_CHECK_EVERY`.
        self._landing_check_at: Dict[Tuple[str, str], float] = {}
        #: ``(cwd, scope) -> (the slot's files, when the full pass ran, held
        #: or live, driver, until when it is quiet, its callees' files)`` for
        #: a held or live driver's slot that pass found quiet
        #: (:meth:`_note_quiet`); a pass skips it while all still hold
        #: (:meth:`_still_quiet`). In memory only, so a restart -- whose first
        #: pass also settles restarts of the previous boot -- ticks every
        #: slot once.
        self._quiet: Dict[Tuple[str, str], Tuple[Any, float, str, str, float, Any]] = {}
        #: ``cwd -> (runs/ stat, scopes, slots without state, scope -> slot
        #: directory)``: a directory's listing, kept while ``runs/`` keeps its
        #: stat (:meth:`_scopes`).
        self._listings: Dict[str, Tuple[tuple, List[str], List[Path], Dict[str, Path]]] = {}
        #: ``slot directory -> (its stat, driver marker)``, kept while the
        #: slot directory keeps its stat (:meth:`_marker`).
        self._markers: Dict[Path, Tuple[tuple, Optional[Dict[str, Any]]]] = {}
        #: Sessions a write asked to be looked at now (:meth:`request_pass`):
        #: the next pass measures those sessions' plan waits whatever their
        #: poll interval says, and does not skip their slots as quiet. By
        #: session, not by slot, because the plan belongs to the session and
        #: its run may sit in a directory outside the session's own
        #: (claunch-gwxi6). A set, so a burst of writes in one decision saves
        #: one entry; taken and cleared at the start of each pass, so a
        #: request that lands while a pass runs is served by the pass after it.
        self._recheck: "set[str]" = set()
        #: Sessions whose failed record a person settled (kill, archive,
        #: remove -- ``SessionManager.settle_hooks``): what they hold in the
        #: resource table is released at the next pass (docs 2.17.2).
        self._settled: "collections.deque[str]" = collections.deque()
        #: When this clock began, and when the resource table was last
        #: revalidated (:meth:`resources_pass`). ``None``: not yet -- the
        #: first pass after a start rechecks every holder.
        self._started_at = time.time()
        self._resources_checked: Optional[float] = None
        self._resource_waiters_checked = False

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        if self._task is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        executors.register(self._dispatch_hook)
        # The directories the previous clock scanned, so a restart does not
        # forget a slot no live session stands in (claunch-gwxi6).
        self._seed_extra_cwds()
        self._task = self._loop.create_task(self._run())
        if self.heartbeat:
            self._beat_thread = threading.Thread(
                target=self._beat_main, name="cflow2-heartbeat", daemon=True)
            self._beat_thread.start()

    async def shutdown(self) -> None:
        self.stop.set()
        executors.register(None)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        thread, self._beat_thread = self._beat_thread, None
        if thread is not None:
            # it wakes on ``stop`` at once; a write in progress is short
            await asyncio.to_thread(thread.join, 5.0)
        if self.heartbeat:
            executors.clear_heartbeat()

    def _dispatch_hook(self, rec: dict, run: Any) -> str:
        """The in-process dispatcher: the runtime ran inside the daemon (an API
        call). Leave it queued, make sure its directory is scanned, wake up."""
        self._add_extra_cwd(_resolve(str(run.store.cwd)))
        self._wake_up()
        return "queued"

    def _wake_up(self) -> None:
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(wake.set)

    def request_pass(self, session: str) -> bool:
        """Have the next pass measure ``session``'s plan waits now
        (claunch-1uvx5.11: a decision saved in the plan pane settles the
        gate those waits poll).

        Cheap on purpose -- a request handler calls it, so it records the
        session and sets the loop's event, and never runs a pass here. A wake
        that lands while a pass is running is served by one more pass: the
        loop clears the event before the pass starts, so any number of
        requests during a pass leave it set once. Returns False when this
        daemon holds no such session -- a wake for a name no slot carries
        would find nothing to measure."""
        try:
            self.manager.get(session)
        except Exception:  # noqa: BLE001 -- not this daemon's session
            return False
        with self._lock:
            self._recheck.add(session)
        self._wake_up()
        return True

    def _add_extra_cwd(self, path: str) -> bool:
        """Keep ``path`` in the scan set, within :data:`MAX_EXTRA_CWDS`, and
        write the set down so a restart takes it up again (claunch-gwxi6).

        The bound is here, in the one place a directory enters the set, so
        neither the announcement (:meth:`remember_cwd`), the in-process
        dispatcher (:meth:`_dispatch_hook`) nor the boot (:meth:`_seed_extra_cwds`)
        can grow the pass past it."""
        with self._lock:
            if path not in self.extra_cwds and len(self.extra_cwds) >= MAX_EXTRA_CWDS:
                log.info("cflow2 clock: not remembering %s: %d outer directories already",
                         path, len(self.extra_cwds))
                return False
            if path in self.extra_cwds:
                return True
            self.extra_cwds.add(path)
            cwds = sorted(self.extra_cwds)
        self._persist_extra_cwds(cwds)
        return True

    def _persist_extra_cwds(self, cwds: Optional[List[str]] = None) -> None:
        """Write the outer directories next to the daemon's other state.

        Not the heartbeat: a normal shutdown clears that file
        (:meth:`shutdown` -> :func:`..cflow2.executors.clear_heartbeat`), so a
        restart reading it would read nothing -- which is exactly the path
        this store exists for. Entries are pruned on the next read by the same
        rule the scan applies (a slot this daemon drives must still be there),
        so the file going stale by itself is not a problem."""
        from .. import atomic

        try:
            path = _cwds_store()
            path.parent.mkdir(parents=True, exist_ok=True)
            if cwds is None:
                with self._lock:
                    cwds = sorted(self.extra_cwds)
            with atomic.scratch(path) as tmp:
                tmp.write_text(json.dumps({"version": 1, "cwds": list(cwds)}),
                               encoding="utf-8")
                atomic.replace(tmp, path)
        except Exception:  # noqa: BLE001 - a lost set costs a rescan, not a run
            log.debug("cflow2 clock: could not write %s", CWDS_STORE, exc_info=True)

    def remember_cwd(self, cwd: str) -> bool:
        """Scan ``cwd`` on the next pass (claunch-gwxi6): whether it was taken.

        :meth:`take_cwd` holds the rule; this is the yes/no half of it."""
        return self.take_cwd(cwd) is None

    def take_cwd(self, cwd: str) -> Optional[str]:
        """Scan ``cwd`` on the next pass; None when taken, else why not.

        The reason is the answer, not a diagnostic: a start that announced a
        directory the clock would not scan must not look like a success
        (claunch-miiov -- the announcement was best effort and its refusal
        silent, so the run simply never ticked).

        A directory is taken when it holds at least one slot this daemon
        drives (:meth:`owns`); up to :data:`MAX_EXTRA_CWDS` directories are
        kept besides the sessions' own. Taking a directory already in the set
        changes nothing, so repeated announces (a re-run, a restart) add no
        entry.

        A v2 start usually runs in the session's own process (the MCP server
        or the CLI), so the daemon never sees it; when that start happened in
        a directory no live session stands in -- a shell that ``cd``-ed into
        another checkout -- the slot is outside :meth:`cwds` and the clock
        never ticks it: its waits stall, its ask is not re-nudged, and its
        person gate reaches neither ``/api/gates`` nor a card. The session's
        runtime announces the slot (``POST /api/cflow2/slot``); the clock
        keeps the directory while it holds a slot and drops it after.

        A path announced for somebody else's session is not scanned, so an
        announcement cannot add stat work for a run this daemon would not
        tick."""
        try:
            path = _resolve(str(cwd or ""))
            scopes = cstore.list_scopes(path)
        except Exception:  # noqa: BLE001 - a bad path is not a slot
            return f"{cwd!r} is not a directory this daemon can read"
        if not path:
            return f"{cwd!r} is not a directory this daemon can read"
        if not any(self._drives(str(path), scope) for scope in scopes):
            return (f"no slot in {path} is one this daemon drives: a slot counts when "
                    f"it names this daemon and its driver session is live, held or "
                    f"paused, or when a start outside any session left its driver "
                    f"marker (.driver)")
        if not self._add_extra_cwd(path):
            return (f"the scan set is full: {MAX_EXTRA_CWDS} outer directories are "
                    f"already remembered")
        self._wake_up()
        return None

    def _seed_extra_cwds(self) -> None:
        """Take up the outer directories the previous daemon wrote down
        (:meth:`_persist_extra_cwds`), so a restart does not forget a slot no
        live session stands in (claunch-gwxi6).

        Each entry is re-checked: it must still hold a slot this daemon drives,
        and the same :data:`MAX_EXTRA_CWDS` bound applies. A directory whose
        slot is gone is dropped here (and the file is rewritten), so a stale
        entry costs one listdir at boot and nothing after."""
        try:
            doc = json.loads(_cwds_store().read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - no file, no paths: nothing to seed
            return
        cwds = doc.get("cwds") if isinstance(doc, dict) else None
        if not isinstance(cwds, list):
            return
        kept: List[str] = []
        for raw in cwds[:MAX_EXTRA_CWDS]:
            try:
                path = _resolve(str(raw))
                scopes = cstore.list_scopes(path)
            except Exception:  # noqa: BLE001 - one bad entry is skipped
                continue
            if path and any(self._drives(str(path), scope) for scope in scopes):
                kept.append(path)
        with self._lock:
            self.extra_cwds.update(kept)
        if kept != list(cwds):
            self._persist_extra_cwds(sorted(self.extra_cwds))

    async def _run(self) -> None:
        assert self._wake is not None
        while not self.stop.is_set():
            try:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=self.poll)
                self._wake.clear()
                self._submitted = time.time()
                try:
                    notices = await pools.background(self.scan)
                finally:
                    self._submitted = 0.0
                for cwd, name, text in notices:
                    self._deliver(cwd, name, text)
                self._start_restarts()
                await self.run_triggers()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("cflow2 clock tick failed")

    def _beat_main(self) -> None:
        """The heartbeat thread: every :data:`HEARTBEAT_EVERY` it writes the
        heartbeat while the clock is working (D) and logs a stall once
        (:meth:`watch`). Its own thread, so a full background pool -- which
        also stops the passes -- shows as a stall instead of as silence."""
        while not self.stop.wait(HEARTBEAT_EVERY):
            try:
                self._beat()
                self.watch()
            except Exception:
                log.exception("cflow2 clock heartbeat thread failed")

    def _mark(self) -> None:
        """A pass made progress (a slot, a probe, a spawn started)."""
        self._progress = time.time()

    def stalled(self, now: Optional[float] = None) -> Optional[str]:
        """Why the clock is not working, or None while it is.

        The heartbeat is written only while the last pass started or made
        progress recently. Stalled is any of: a pass that has made no progress
        for :data:`PROGRESS_MAX`; a pass handed to the background pool that
        has not started for :data:`SCHEDULE_MAX` (no pool thread was free to
        run it); or, between passes, no pass started for
        :data:`PROGRESS_MAX` (the loop is held up before it submits one --
        a trigger, a restart). Before the first pass nothing is judged.
        """
        stall = self._stall(time.time() if now is None else now)
        return stall[2] if stall else None

    def _stall(self, now: float) -> Optional[Tuple[str, float, str]]:
        """``(kind, since, why)`` of the current stall, or None. ``kind`` and
        ``since`` (the last moment the clock was seen working) stay the same
        for one stall; ``why`` carries the elapsed seconds for the log."""
        if self._scanning:
            if now - self._progress > PROGRESS_MAX:
                return ("no-progress", self._progress,
                        f"the pass has made no progress for {now - self._progress:.0f}s")
        elif self._submitted:
            if now - self._submitted > SCHEDULE_MAX:
                return ("not-scheduled", self._submitted,
                        f"the pass has not started {now - self._submitted:.0f}s after it "
                        f"was handed to the background pool (no free pool thread)")
        elif self._progress and now - self._progress > PROGRESS_MAX:
            return ("no-pass", self._progress,
                    f"no pass has started for {now - self._progress:.0f}s")
        return None

    def state(self, now: Optional[float] = None) -> Dict[str, Any]:
        """What ``/api/health`` and ``/api/cflow2/run`` publish about the clock
        (claunch-2ybw3.14 (4)): ``state`` is ``ok``, ``stalled`` or ``idle``
        (no pass has run yet); while stalled, ``kind`` names which of the
        :meth:`stalled` conditions holds and ``since`` is the epoch second the
        clock was last seen working. Every field is fixed for the length of one
        stall, so a page polling this does not redraw on each poll. Nothing
        here names a path or a stack -- health is read without a credential."""
        now = time.time() if now is None else now
        stall = self._stall(now)
        if stall is not None:
            return {"state": "stalled", "kind": stall[0], "since": stall[1]}
        if not (self._progress or self._scanning or self._submitted):
            return {"state": "idle", "kind": None, "since": None}
        return {"state": "ok", "kind": None, "since": None}

    def watch(self, now: Optional[float] = None) -> Optional[str]:
        """Log a stall once, with every thread's stack -- the in-process
        evidence py-spy cannot read from this free-threaded daemon. Returns
        the stacks it logged (None when nothing new was logged)."""
        now = time.time() if now is None else now
        why = self.stalled(now)
        if why is None:
            if self._stall_logged is not None:
                self._stall_logged = None
                log.warning("cflow2 clock resumed: the heartbeat is written again")
            return None
        key = (self._progress, self._submitted)
        if self._stall_logged == key:
            return None
        self._stall_logged = key
        stacks = thread_stacks()
        log.warning("cflow2 clock stalled: %s; the heartbeat is withheld so "
                    "delegations fall back. Thread stacks:\n%s", why, stacks)
        return stacks

    def _beat(self, force: bool = False, now: Optional[float] = None) -> None:
        if not self.heartbeat or self.stop.is_set():
            return
        now = time.time() if now is None else now
        if not force:
            if now - self._last_beat < HEARTBEAT_EVERY:
                return
            if self.stalled(now):
                return  # stuck or never scheduled: let it go stale so runs fall back
        try:
            executors.write_heartbeat(self._cwds, self.poll)
            self._last_beat = now
        except OSError:
            log.exception("cannot write the cflow2 dispatch heartbeat")

    def _probe(self, probe: Any, cwd: str, *args: Any, **kwargs: Any) -> Any:
        """The probe runner the runtime gets: marks progress and keeps the
        heartbeat fresh between probes."""
        self._mark()
        self._beat()
        assert self.probe_runner is not None
        return self.probe_runner(probe, cwd, *args, **kwargs)

    def _deliver(self, cwd: str, name: str, text: str) -> bool:
        """Type ``text`` into the session driving the run in ``(cwd, name)``.

        Returns whether a session took the notice. Every way it does not land
        is journalled as ``delivery_failed`` with a ``why`` a reader can count
        on (claunch-5qb5u): ``no_session`` (the manager does not hold the
        slot's session), ``exited`` (it ended), ``held`` (a held session's
        wake was refused), ``queue`` (``queue_delivery`` raised). This used to
        swallow the error into the log and return nothing, so the one
        re-nudge of a wait (claunch-3sen5) could miss its driver with no trace
        anywhere -- and the run sat at its choose showing ``running``."""
        # a side run's slot (``s1+stack``) or a nested run's is driven by the
        # session of its main slot (doc 2.9)
        if not cstore.is_own(name):
            return False
        try:
            session = self.manager.get(cstore.session_of(name))
        except Exception as exc:
            self._delivery_failed(cwd, name, "no_session", exc)
            return False
        if getattr(session, "exited", True):
            # A held driver wakes for its notice (claunch-5l35i).
            if getattr(session, "held_at", None):
                try:
                    self.manager.wake_soon(session.sdef.name, by="cflow2",
                                           deliver=text)
                except Exception as exc:
                    self._delivery_failed(cwd, name, "held", exc)
                    return False
                return True
            self._delivery_failed(cwd, name, "exited", None)
            return False
        try:
            with delivery_wake("cflow2"):
                session.queue_delivery(text)
        except Exception as exc:
            self._delivery_failed(cwd, name, "queue", exc)
            return False
        return True

    def _delivery_failed(self, cwd: str, name: str, why: str,
                         exc: Optional[BaseException]) -> None:
        """Record one notice that did not reach its driver (claunch-5qb5u).

        ``why`` is one of ``no_session`` / ``exited`` / ``held`` / ``queue``
        (see :meth:`_deliver`), so a later read of the run can tell "nobody
        was there" from "the session ended" without parsing prose. The record
        is queued for the scan thread (:meth:`_drain_delivery_failures`);
        writing the journal here could block the daemon's event loop.
        """
        if exc is not None:
            log.warning("cflow2 notice delivery to %r failed (%s): %s", name, why, exc)
        else:
            log.info("cflow2 notice for %r not typed (%s)", name, why)
        # Collected, not written here: some notices are delivered on the
        # daemon's event loop, and a journal write is an fsync. The scan
        # thread drains this into the journal (``_drain_delivery_failures``),
        # so a failed delivery never holds the loop.
        self._delivery_failures.append(
            (cwd, name, why, str(exc)[:300] if exc is not None else None))

    def _drain_delivery_failures(self) -> None:
        """Write the delivery failures collected since the last pass into
        their runs' journals (claunch-5qb5u). Best effort: a store that cannot
        be written only logs."""
        while self._delivery_failures:
            cwd, name, why, detail = self._delivery_failures.popleft()
            try:
                runtime.note("delivery_failed", cwd=cwd, scope=name, why=why,
                             detail=detail)
            except Exception:  # noqa: BLE001 - the journal is not the delivery
                log.exception("cflow2 could not journal a delivery failure for %r", name)

    # -- side runs (doc 2.9) --------------------------------------------
    def session_exited(self, session: Any) -> None:
        """Exit hook (``SessionManager.exit_hooks``): the session's side runs
        end with it. Runs on the loop, so it only records; the next pass
        aborts them. A pause is not an ending (the session comes back)."""
        if getattr(session, "paused_at", None):
            return
        sdef = getattr(session, "sdef", None)
        name = str(getattr(sdef, "name", "") or "")
        cwd = str(getattr(sdef, "cwd", "") or "")
        if not name or not cwd:
            return
        self._exits.append((name, cwd, bool(getattr(session, "failed_at", None))))
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(wake.set)

    def session_settled(self, session: Any) -> None:
        """Settle hook (``SessionManager.settle_hooks``): a failed record a
        person ended. Its exit kept its resource-table entries (a failed
        session may come back); now they go, at the next pass."""
        name = str(getattr(getattr(session, "sdef", None), "name", "") or "")
        if name:
            self._settled.append(name)

    def _release_resources(self, name: str) -> None:
        try:
            dropped = cresources.release_session(name)
        except cresources.TableError as exc:
            log.warning("cflow2 clock could not release the resources of %r: %s", name, exc)
            self._settled.append(name)  # tried again at the next pass
            return
        for key, entry in dropped:
            log.info("cflow2 clock: session %s ended; released %s (%s)", name, key,
                     entry.get("instance"))

    def resources_pass(self, now: Optional[float] = None) -> None:
        """The resource table after restarts and endings (docs 2.17.2):
        settled failed records release theirs; holders whose run no longer
        holds the key are dropped -- at the first pass after a start and every
        :data:`RESOURCE_RECHECK` seconds; waiters likewise once
        :data:`cresources.WAITER_GRACE` has passed since the start."""
        while self._settled:
            name = self._settled.popleft()
            if self._live(name) is None:
                self._release_resources(name)
        clock_now = time.time() if now is None else float(now)
        if self._resources_checked is not None \
                and clock_now - self._resources_checked < RESOURCE_RECHECK:
            return
        self._resources_checked = clock_now
        waiters = clock_now - self._started_at >= cresources.WAITER_GRACE
        try:
            dropped = cresources.revalidate(waiters=waiters)
        except cresources.TableError as exc:
            log.warning("cflow2 clock could not revalidate the resource table: %s", exc)
            self._resources_checked = None
            return
        for key, entry in dropped:
            log.info("cflow2 clock: released %s held by %s|%s (run gone)", key,
                     entry.get("scope"), entry.get("instance"))

    def mesh_delivered(self, session: str, msgs: List[Dict[str, Any]]) -> None:
        """Mesh hook (``MeshManager.delivered_hooks``, claunch-az237.16): a
        block was typed into ``session``. Runs on the loop, so it only
        records and wakes the clock; the next pass offers the messages to
        that session's ``wait.wake`` waits (:meth:`wake_waits`)."""
        if not session or not msgs:
            return
        self._deliveries.append((str(session), list(msgs)))
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(wake.set)

    def wake_waits(self, cwds: Sequence[str], now: Optional[float] = None) -> List[str]:
        """Offer the recorded deliveries to the runs their session drives
        (its main slot and the nested and side slots that read as it --
        :func:`..cflow2.store.session_of`). A matching wait is marked woken
        and measured on this same pass (:func:`..cflow2.runtime.mesh_wake`).
        Returns ``<scope>:<instance>`` for each wait marked."""
        if not self._deliveries:
            return []
        by_session: Dict[str, List[Dict[str, Any]]] = {}
        while self._deliveries:
            name, msgs = self._deliveries.popleft()
            by_session.setdefault(name, []).extend(msgs)
        marked: List[str] = []
        for cwd in cwds:
            for scope in cstore.list_scopes(cwd):
                if not self._drives(cwd, scope):
                    continue
                try:
                    msgs = by_session.get(cstore.session_of(scope))
                except Exception:
                    continue
                if not msgs:
                    continue
                try:
                    for iid in runtime.mesh_wake(msgs, now, cwd=cwd, scope=scope):
                        marked.append(f"{scope}:{iid}")
                        self._quiet.pop((cwd, scope), None)
                except (runtime.FlowError, cstore.StoreError) as exc:
                    log.debug("cflow2 wake skipped %s/%s: %s", cwd, scope, exc)
                except Exception:
                    log.exception("cflow2 wake failed on %s/%s", cwd, scope)
        return marked

    def landing_wait_notices(self, cwd: str, scope: str,
                             now: Optional[float] = None) -> int:
        """Tell the person at the driver's session that a landing request has
        stood unanswered (claunch-az237.20).

        The wait no longer has a cap: the daemon polls the landing probe for as
        long as the request stands, so nothing ends it but the merge, a newer
        answer, or the person. This card is how the person learns the wait is
        standing -- once at :data:`LANDING_NOTIFY_AFTER`, then every
        :data:`LANDING_NOTIFY_EVERY` while it stands. The run is not stopped and
        nothing is typed into the agent's terminal: ``Session.notify`` shows it
        to whoever is looking at the session, which is the door meant for the
        person rather than the program.

        The clock keeps ``since``/``last`` in memory: a daemon restart restarts
        the interval, which only delays a card, never repeats one early.
        Returns how many viewers were shown it."""
        key = (cwd, scope)
        st = cstore.RunStore(cwd, scope)
        if not st.exists():
            self._landing_notified.pop(key, None)
            return 0
        try:
            state = st.load_state()
        except cstore.StoreError:
            return 0
        inst = None
        if state.get("status") in runtime.LIVE_STATUSES:
            for iid in state.get("active") or []:
                rec = (state.get("inst") or {}).get(iid) or {}
                if rec.get("await") != runtime.AW_WAIT:
                    continue
                if any(seg.split("@", 1)[0] in LANDING_WAIT_LABELS
                       for seg in _NODE_SEG.split(str(rec.get("node") or ""))):
                    inst = rec
                    break
        if inst is None:
            self._landing_notified.pop(key, None)
            return 0
        clock_now = time.time() if now is None else float(now)
        seen = self._landing_notified.setdefault(key, {"since": clock_now, "last": None})
        waited = clock_now - float(seen.get("since") or clock_now)
        if waited < LANDING_NOTIFY_AFTER:
            return 0
        last = seen.get("last")
        if last is not None and clock_now - float(last) < LANDING_NOTIFY_EVERY:
            return 0
        driver = str(state.get("driver") or "") or _name(scope)
        try:
            session = self.manager.get(driver)
        except Exception:  # noqa: BLE001 - no session, no card
            session = None
        if session is None or not hasattr(session, "notify"):
            return 0
        req = state.get("landing_request") or {}
        issues = ", ".join(str(i) for i in (req.get("issues") or []) if i) \
            or str(req.get("issue") or "")
        tip = str(req.get("tip") or "")
        owner = str(req.get("owner") or "")
        bits = [f"착지 대기 {int(waited // 60)}분 — {issues or '이슈 미상'}"]
        if tip:
            bits.append(f"tip {tip[:12]}")
        if req.get("failure"):
            bits.append(f"큐에 들어가지 못함: {req['failure']}")
        else:
            bits.append(f"수신자 {owner}" if owner else "수신자 없음(NOT queued)")
        text = (", ".join(bits)
                + ". 런은 멈추지 않고 계속 확인한다. 직접 머지하거나, "
                  "이 세션에 요청을 거두라고 지시할 수 있다.")
        try:
            shown = int(session.notify(text, ttl=120.0, level="warn") or 0)
        except Exception:  # noqa: BLE001 - the interval is not spent on a failed card
            log.exception("cflow2 clock: landing wait card for %r failed", driver)
            return 0
        seen["last"] = clock_now
        log.info("cflow2 clock: landing wait of %s/%s shown to %r (%d viewer(s))",
                 cwd, scope, driver, shown)
        return shown

    def end_sides(self, now: Optional[float] = None) -> List[Tuple[str, str]]:
        """End what a session's exit leaves behind: its live side runs are
        aborted, and a run still standing at an end gate is finished.

        ``(cwd, slot)`` aborted. A session that is back (redefine, respawn)
        keeps its runs and sides both.
        """
        out: List[Tuple[str, str]] = []
        while self._exits:
            name, cwd, failed = self._exits.popleft()
            if self._live(name) is not None:
                continue  # back already (redefine, respawn): the sides go on
            try:
                resolved = _resolve(cwd)
                for scope in runtime.abort_sides(name, resolved, f"session {name} ended",
                                                 now=now):
                    out.append((resolved, scope))
            except Exception:
                log.exception("cflow2 clock could not end the side runs of %r", name)
            if failed:
                # Nobody ended it -- the program crashed, or its relaunch was
                # refused (memory pressure) -- so nobody answered the end
                # gate either; the run waits for the session to come back.
                # On 2026-11-20 seven runs were finished this way while their
                # sessions were only refused a restore.
                log.info("cflow2 clock: %r failed; its run is left at its gate", name)
            else:
                # what it holds or waits for in the resource table goes with
                # it; a failed record keeps it until a person settles it
                # (:meth:`session_settled`, docs 2.17.2)
                self._release_resources(name)
                self._end_run_at_gate(name, cwd, now=now)
            # An ending can settle a gate (the end gate above): the ended
            # session's run is compared once more, since no pass drives it now.
            self.sync_gates([name])
        return out

    def _end_run_at_gate(self, name: str, cwd: str, *, now: Optional[float] = None) -> None:
        """A person's ending answers the round's last question too.

        The end gates (``end-decision`` / ``release-decision``) ask whether to
        end. A person who kills the session instead of answering has answered
        the same thing, only by another route: the run finishes done, the
        session's transcript gets the ending block, and the parent hears of
        it. Without this the run stayed ``waiting_approval`` forever with no
        terminal left to answer it (:func:`..cflow2.runtime.end_on_session_exit`
        holds the rule and its bounds).

        Runs in the scan's thread -- it takes the run lock and writes the
        transcript file -- and only for sessions that really are gone.
        """
        try:
            resolved = _resolve(cwd)
            # The slot is qualified (``s15@main``) once it has been moved; a
            # slot written before the qualifier is the bare session name.
            scope = ""
            for candidate in (cstore.normalize_scope(name), cstore.main_scope(name)):
                if runtime.RunStore(resolved, candidate).exists():
                    scope = candidate
                    break
            # Most sessions drive no v2 run at all, so an ordinary ending
            # costs one exists() here and no exception.
            if not scope:
                return
            done = runtime.end_on_session_exit(cwd=resolved, scope=scope,
                                               by=EXIT_BY, now=now)
        except Exception:
            log.exception("cflow2 clock could not finish the run of %r", name)
            return
        if not done.get("finished"):
            log.info("cflow2 clock: %r ended; its run was left as it was (%s)",
                     name, done.get("why"))
            return
        run_id = str(done.get("run") or "")
        ask = str(done.get("ask") or "")
        log.info("cflow2 clock: %r ended at %s; run %s finished", name, ask, run_id)
        self._append_transcript(name, exit_block(name, run_id, ask))
        self._tell_overseer(name)

    def _append_transcript(self, name: str, block: str) -> None:
        """Append the ending block to a session that has already exited.

        :meth:`Session.append_wal` refuses an exited session (it is the
        record-before-ending act of a session still running); this one lands
        after, so it opens the same log path itself, append-only and flushed.
        A failure is logged: nothing downstream depends on the block, but a
        record that did not land is worth seeing in the daemon log.
        """
        path = paths.session_log(name)
        try:
            with path.open("ab") as log_file:
                log_file.write(block.encode("utf-8"))
                log_file.flush()
        except OSError:
            log.exception("cflow2 clock: could not write the ending of %r", name)

    def _tell_overseer(self, name: str) -> None:
        """Tell the session's parent (the overseer) that it ended.

        The daemon's other ending notice (kill-on-end) goes through the v1
        clock's event queue; this one is typed into the parent's terminal,
        which is the channel a live sibling is reached on. No parent, or one
        that is gone, means nobody to tell -- the transcript keeps the record.
        """
        try:
            session = self.manager.get(name)
        except Exception:
            return
        parent = str(getattr(getattr(session, "sdef", None), "parent", "") or "")
        if not parent:
            return
        text = (f"# claunch cflow2: session ended -- machine-generated\n"
                f"child: {name} — ended while at an end gate; its run finished "
                f"(the ending record is in its transcript)\n")
        cwd = str(getattr(getattr(session, "sdef", None), "cwd", "") or "")
        self._deliver(cwd, parent, text)

    # -- what to scan ----------------------------------------------------
    def _live_sessions(self) -> List[Any]:
        try:
            sessions = self.manager.list()
        except Exception:
            return []
        return [s for s in sessions if not getattr(s, "exited", True)]

    def _live(self, name: Optional[str]) -> Optional[Any]:
        if not name:
            return None
        try:
            # a slot name reads as the session that drives it (doc 2.9)
            if not cstore.is_own(name):
                return None
            session = self.manager.get(cstore.session_of(name))
        except Exception:
            return None
        return None if getattr(session, "exited", True) else session

    def _live_or_restoring(self, name: Optional[str]) -> bool:
        """Whether ``name`` is live, or an exited record the restore queue
        still owes a relaunch (``delayed_at``, manager._defer_restore).

        Only the delegation check of a running child asks this (claunch-r8chk):
        after a daemon restart the queue starts a delayed child 1-9 minutes
        later, and :meth:`_live` reads it as ended in that window. Every other
        caller of :meth:`_live` needs a running process or asks whether an
        ending happened, so it stays as it is. A person's hold (``held_at``
        without ``delayed_at``) still reads as ended.

        No time cap is needed: every way out of the delayed state clears
        ``delayed_at`` in manager.py -- the relaunch (``_delayed_woken``),
        ``fail_delayed``, ``_pin_hold`` and ``unhold`` -- and the next check
        then reads the record as it ends. A new path that leaves
        ``delayed_at`` set on a record nobody relaunches would hold the
        delegation until its route's ``budget.seconds`` (:meth:`_budget`), and
        without one indefinitely -- improv-worker-v2 declares none.
        """
        if self._live(name) is not None:
            return True
        try:
            if not name or not cstore.is_own(name):
                return False
            session = self.manager.get(cstore.session_of(name))
        except Exception:
            return False
        return bool(getattr(session, "exited", True)
                    and getattr(session, "delayed_at", None))

    def _find_child(self, parent: str, marker: str) -> Optional[str]:
        """A child of ``parent`` whose task carries ``marker`` (live first)."""
        try:
            names = list(self.manager.children(parent))
        except Exception:
            return None
        found: List[Tuple[bool, str]] = []
        for name in names:
            try:
                session = self.manager.get(name)
            except Exception:
                continue
            task = str(getattr(getattr(session, "sdef", None), "task", "") or "")
            if marker in task:
                found.append((bool(getattr(session, "exited", False)), name))
        return sorted(found)[0][1] if found else None

    def owns(self, scope: str) -> bool:
        """Whether this daemon drives the slot ``scope`` (claunch-7iub9).

        It does when the slot names this daemon (``s15@main`` -- the
        ``@<daemon>`` of :func:`..cflow2.store.daemon_of`, claunch-9jmdz) and
        its driver session (:func:`..cflow2.store.session_of` -- a side or
        nested slot reads as its main one) is one of this daemon's sessions
        and has not ended: live, or held or paused (it comes back, and a held
        driver is woken by its notice -- :meth:`_deliver`). A slot of another
        daemon is not this one's even when a session here has the same name,
        held or paused records included. A slot not moved yet (no
        ``@<daemon>``) is decided by the session name alone, as before.

        Every other slot is left alone, whatever directory it stands in. Two
        daemons (a named instance and the default) can have sessions in the
        same directory; the scan reads every slot there, and without this
        check both ticked every run -- one daemon ran the other's restart
        with its own ``CLAUNCH_DAEMON`` and the services it started belonged
        to the wrong daemon from then on.

        A run whose driver ended (exited without a hold or a pause), or that
        names no session (``default``), has no owner: no daemon ticks it.
        Every clock action is either told to the driver or done on its behalf
        (a restart carries its ``CLAUNCH_SESSION``), and an ended session is
        not there to take either; a session record with the same name may be
        another one's from long ago, on either daemon. The driver's own calls
        still advance the run (``flow_status`` checks its waits), and a driver
        respawned on this daemon owns it again on the next pass. Side runs of
        an exited session are aborted by :meth:`end_sides` all the same --
        that path starts from this daemon's own exit hook, not from the scan.
        """
        name = cstore.session_of(scope)
        if not name or name == cstore.DEFAULT_SCOPE or not cstore.is_own(scope):
            return False
        try:
            session = self.manager.get(name)
        except Exception:
            return False
        if session is None:
            return False
        if not getattr(session, "exited", True):
            return True
        return bool(getattr(session, "held_at", None) or getattr(session, "paused_at", None))

    def _scopes(self, cwd: str) -> List[str]:
        """``cstore.list_scopes(cwd)``, kept while ``runs/`` keeps its stat.

        Adding, removing or renaming a slot moves ``runs/``; a slot that held
        no state at the last listing is re-checked, since writing its first
        state file does not. A ``runs/`` written within the racy margin
        (:data:`_RACY_NS`) is listed again. The listing stats two or three
        files per slot, and the dashboard's rail poll walked every slot of 28
        directories on every poll for the same answer (claunch-lrt95.8.1)."""
        key = _resolve(cwd)
        base = Path(key) / cstore.BASE_DIR / "runs"
        try:
            d = os.stat(base)
            stamp: Optional[tuple] = (d.st_dev, d.st_ino, d.st_mtime_ns)
            if time.time_ns() - d.st_mtime_ns <= _RACY_NS:
                stamp = None
        except FileNotFoundError:
            stamp = ("absent",)                 # creating runs/ makes the stat succeed
        except OSError:
            stamp = None
        hit = self._listings.get(key)
        if (stamp is not None and hit is not None and hit[0] == stamp
                and not any(cstore.slot_holds_run(p) for p in hit[2])):
            return list(hit[1])
        scopes, pending = cstore.list_scopes_detail(cwd)
        if hit is not None:
            # Slots removed since the last listing take their markers along.
            gone = set(hit[3].values()) - {self._listings_dir(hit, s) for s in scopes}
            for slot in gone:
                self._markers.pop(slot, None)
        if stamp is not None:
            self._listings[key] = (stamp, scopes, pending, {})
        else:
            self._listings.pop(key, None)
        return list(scopes)

    @staticmethod
    def _listings_dir(hit: tuple, scope: str) -> Optional[Path]:
        return hit[3].get(scope)

    def _slot_dir(self, cwd: str, scope: str) -> Path:
        """``RunStore(cwd, scope).dir``, remembered with ``cwd``'s listing."""
        # The scan's directories are resolved already (:meth:`cwds`): resolve
        # only a path the listing does not know as written.
        hit = self._listings.get(cwd)
        if hit is None:
            hit = self._listings.get(_resolve(cwd))
        dirs = hit[3] if hit is not None else None
        if dirs is not None:
            found = dirs.get(scope)
            if found is not None:
                return found
        found = cstore.RunStore(cwd, scope).dir
        if dirs is not None:
            dirs[scope] = found
        return found

    def _marker(self, cwd: str, scope: str) -> Optional[Dict[str, Any]]:
        """``cstore.driver_marker`` of the slot, kept while the slot
        directory keeps its stat: writing or removing the marker moves it.
        A directory written within the racy margin is read again."""
        slot = self._slot_dir(cwd, scope)
        try:
            d = os.stat(slot)
            stamp: Optional[tuple] = (d.st_dev, d.st_ino, d.st_mtime_ns)
            if time.time_ns() - d.st_mtime_ns <= _RACY_NS:
                stamp = None
        except OSError:
            stamp = None
        hit = self._markers.get(slot)
        if stamp is not None and hit is not None and hit[0] == stamp:
            return hit[1]
        doc = cstore.driver_marker(slot)
        if stamp is not None:
            self._markers[slot] = (stamp, doc)
        else:
            self._markers.pop(slot, None)
        return doc

    def _sessionless(self, cwd: str, scope: str) -> bool:
        """Whether a run started outside any session still stands in this slot
        (claunch-miiov).

        A CLI start in a plain shell names a driver no session record belongs
        to; without this the slot had no owner and the clock never ticked it
        (its queued fork stayed queued forever). The CLI leaves a driver
        marker naming this daemon (:func:`..cflow2.store.driver_marker`), and
        the slot counts while that run is live. The marker is dropped here on
        the first pass that finds the run no longer live, so the directory
        leaves the scan set on the next pass."""
        try:
            doc = self._marker(cwd, scope)
        except Exception:  # noqa: BLE001 - an unreadable slot is not one
            return False
        if not doc:
            return False
        try:
            st = cstore.RunStore(cwd, scope)
        except Exception:  # noqa: BLE001 - an unreadable slot is not one
            return False
        try:
            mine = cstore.current_daemon()
        except Exception:  # noqa: BLE001 - no daemon id, no claim
            return False
        if str(doc.get("daemon") or "") != mine:
            return False
        # Only a driver with no session record at all: a session that ended
        # keeps the rule it had (nobody ticks its run until it comes back),
        # so the marker cannot resurrect a finished driver's run.
        name = cstore.session_of(scope)
        if name and name != cstore.DEFAULT_SCOPE:
            # The real registry answers an unknown name with ManagerError, not
            # KeyError (claunch-miiov review): catching only KeyError let the
            # absent record fall into the "broken manager" branch below, so a
            # marker on a NAMED scope never drove anything in production. A
            # stub that raised KeyError hid exactly that.
            from .manager import ManagerError  # local: manager imports the api

            try:
                if self.manager.get(name) is not None:
                    return False
            except ManagerError:
                pass
            except Exception:  # noqa: BLE001 - a broken manager claims nothing
                return False
        try:
            state = st.load_state()
        except Exception:  # noqa: BLE001 - no readable run, no marker
            return False
        if str(state.get("status") or "") in runtime.LIVE_STATUSES:
            return True
        cstore.clear_driver_marker(st.dir)
        return False

    def _marked(self, cwd: str, scope: str) -> bool:
        """Whether the slot carries a driver marker, without judging it."""
        try:
            return self._marker(cwd, scope) is not None
        except Exception:  # noqa: BLE001 - an unreadable slot carries none
            return False

    def _drives(self, cwd: str, scope: str) -> bool:
        """Whether this clock ticks ``scope`` in ``cwd``: its driver is one of
        this daemon's sessions (:meth:`owns`), or the run was started outside
        any session and is still live (:meth:`_sessionless`)."""
        return self.owns(scope) or self._sessionless(cwd, scope)

    def trigger_cwds(self) -> List[str]:
        """The directories a trigger's push is performed against: the last
        scan's, or a fresh walk when no scan has run yet.

        One expression, in one place, because two callers now need the same
        answer and must not be able to drift: :meth:`run_triggers` routes a
        landing request with it, and the landing-target probe
        (``api.h_cflow2_landing_target``) asks *before* the request whether
        there is anybody to route it to. A probe measuring a different set
        could say "there is a target" where the push then found none --
        precisely the disagreement asking first exists to prevent. The
        residual race (the set changing between the probe and the push) is
        the one the ``NOT queued`` path already handles at ``landing-nudge``.
        """
        return list(self._cwds) or self.cwds()

    def cwds(self) -> List[str]:
        out: Set[str] = set()
        for session in self._live_sessions():
            cwd = getattr(getattr(session, "sdef", None), "cwd", "") or ""
            if cwd:
                out.add(_resolve(cwd))
        with self._lock:
            extra = set(self.extra_cwds)
        dropped = False
        for cwd in extra:
            scopes = self._scopes(cwd)
            # A directory this daemon drives stays: a live session's slot, a
            # held or paused one, or a sessionless slot that still runs
            # (:meth:`_drives`). A directory whose only claim was a sessionless
            # start carries a driver marker; when that run ends the marker is
            # dropped and the directory leaves the set on the same pass, so a
            # finished run is not kept in the scan set (claunch-miiov). A
            # directory the in-process dispatcher added and no marker names
            # keeps the rule it had: it stays while it holds any slot, whose
            # runs are simply not this daemon's to tick (claunch-7iub9).
            marked = any(self._marked(cwd, scope) for scope in scopes)
            if any(self._drives(cwd, scope) for scope in scopes) or (scopes and not marked):
                out.add(cwd)
            else:
                with self._lock:
                    self.extra_cwds.discard(cwd)
                    self._dropped_cwds.add(cwd)
                dropped = True
        if dropped:
            # The set is what a restart takes up; the dropped directory must
            # not come back through it (claunch-gwxi6).
            self._persist_extra_cwds()
        return sorted(out)

    # -- the tick ----------------------------------------------------------
    def scan(self, now: Optional[float] = None) -> List[Notice]:
        """One pass over every run. Blocking (probes, file writes, a spawn
        call to this daemon's API): run it in a thread. Returns the notices
        to type into sessions."""
        if self.stop.is_set():
            return []
        # started: from here a stall is "no progress", not "never scheduled"
        self._scanning = True
        self._submitted = 0.0
        self._mark()
        notices: List[Notice] = []
        try:
            self._drain_delivery_failures()
            cwds = self.cwds()
            self._cwds = cwds
            # Taken before the slots are walked: a request that lands from
            # here on is served by the next pass, and the loop wakes for it
            # (:meth:`request_pass`).
            with self._lock:
                requested, self._recheck = self._recheck, set()
            self._beat(force=True)
            self.end_sides(now)
            self.resources_pass(now)
            self.wake_waits(cwds, now)
            self._mark()
            for cwd in cwds:
                for scope in self._scopes(cwd):
                    if self.stop.is_set():
                        return notices
                    if not self._drives(cwd, scope):
                        # another daemon's session, or one that ended
                        self._open_delegations.pop((cwd, scope), None)
                        continue
                    # Before the quiet check: a landing wait that has stood for
                    # half an hour is exactly a slot with nothing else moving,
                    # and its person is who we owe the card to
                    # (claunch-az237.20). The check reads the state file, which
                    # the quiet check exists to spare: it runs once per
                    # LANDING_CHECK_EVERY, a granularity of no consequence to a
                    # 30-minute threshold.
                    lkey = (cwd, scope)
                    wall = time.monotonic()
                    if (wall - self._landing_check_at.get(lkey, 0.0)
                            >= LANDING_CHECK_EVERY):
                        self._landing_check_at[lkey] = wall
                        try:
                            self.landing_wait_notices(cwd, scope, now)
                        except Exception:  # noqa: BLE001 - one slot must not end the pass
                            log.exception("cflow2 landing wait card failed on %s/%s",
                                          cwd, scope)
                    # A write asked for this run to be looked at now (a plan
                    # decision, :meth:`request_pass`): its plan wait is measured
                    # whatever its interval says, and a held slot it stands in
                    # is not skipped as quiet -- the decision is what would have
                    # moved it.
                    probe_now = cstore.session_of(scope) in requested
                    if probe_now:
                        self._quiet.pop((cwd, scope), None)
                    if self._still_quiet(cwd, scope, now):
                        continue
                    self._quiet.pop((cwd, scope), None)
                    self._mark()
                    self._beat()
                    try:
                        self.tick_slot(cwd, scope, now, notices, probe_now=probe_now)
                        self._note_quiet(cwd, scope, now)
                    except (runtime.FlowError, cstore.StoreError) as exc:
                        log.debug("cflow2 clock skipped %s/%s: %s", cwd, scope, exc)
                    except Exception:
                        log.exception("cflow2 clock failed on %s/%s", cwd, scope)
            self._mark()
            self.sync_gates()
        finally:
            self._scanning = False
        return notices

    def sync_gates(self, names: Optional[Sequence[str]] = None) -> None:
        """Compare the runs of the sessions this clock drives (live, held or
        paused) -- or of ``names`` -- with the daemon's gate registry
        (claunch-6vq2m.1), so a gate is recorded when it opens whether or not
        a dashboard is polling. Each slot is read only when its files changed
        since the last comparison (``cflow2_web.rail_entries``).

        A session may drive a second slot outside its own directory (a start
        from a shell that ``cd``-ed into another checkout, claunch-gwxi6):
        those slots are compared too, so their gates are recorded and served
        by ``/api/gates`` -- the rail row keeps the session-directory slot as
        its identity and gathers the outer slots' answers."""
        from . import cflow2_web, gate_registry

        if gate_registry.active() is None:
            return
        pairs = []
        try:
            sessions = list(self.manager.list())
        except Exception:  # noqa: BLE001
            return
        wanted = set(names) if names is not None else None
        for session in sessions:
            sdef = getattr(session, "sdef", None)
            name = str(getattr(sdef, "name", "") or "")
            cwd = str(getattr(sdef, "cwd", "") or "")
            if not name or not cwd:
                continue
            if wanted is not None:
                if name in wanted:
                    pairs.append((name, cwd))
            elif self.owns(name):
                pairs.append((name, cwd))
        try:
            cflow2_web.rail_entries(pairs)
        except Exception:  # noqa: BLE001 - the next pass compares again
            log.exception("cflow2 clock could not compare the gate registry")
        # Slots outside the session's own directory (claunch-gwxi6): a second
        # run started in another checkout has the session's name and its own
        # gates. The rail row keeps the session-directory slot; these pairs
        # are read for the registry alone, so a gate of that slot is recorded
        # (and served by /api/gates) whether or not its card is drawn.
        have = {(name, _resolve(cwd)) for name, cwd in pairs}
        extra = [p for p in self.slot_pairs(wanted) if p not in have]
        if extra:
            try:
                cflow2_web.rail_entries(extra)
            except Exception:  # noqa: BLE001 - the next pass compares again
                log.exception("cflow2 clock could not compare the outer slots")
        # A directory dropped from the scan set (:meth:`cwds`) lost its slots:
        # the rows its runs opened can no longer be compared, so they close
        # here rather than stay open in ``/api/gates`` forever (claunch-gwxi6).
        with self._lock:
            dropped, self._dropped_cwds = sorted(self._dropped_cwds), set()
        registry = gate_registry.active()
        for cwd in dropped:
            try:
                registry.close_cwd(cwd, gate_registry.CLOSE_RUN_ENDED)
            except Exception:  # noqa: BLE001 - the next pass tries again
                log.exception("cflow2 clock could not close the gates of %s", cwd)

    def slot_pairs(self, names: Optional[Sequence[str]]) -> List[Tuple[str, str]]:
        """``(session, cwd)`` of every run slot this clock drives, in every
        directory it scans (claunch-gwxi6).

        ``names`` narrows to those sessions (a lifecycle close asks about one
        session). A run whose scope names a session the daemon does not drive
        is left out, as is the unscoped ``default`` slot."""
        out: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()
        for cwd in self.trigger_cwds():
            try:
                scopes = self._scopes(cwd)
            except Exception:  # noqa: BLE001 - one unreadable directory
                continue
            for scope in scopes:
                name = cstore.session_of(scope)
                if not name or name == cstore.DEFAULT_SCOPE:
                    continue
                if names is not None:
                    if name not in names:
                        continue
                elif not self._drives(cwd, scope):
                    continue
                pair = (name, _resolve(cwd))
                if pair in seen:
                    continue
                seen.add(pair)
                out.append(pair)
        return out

    # -- held drivers ------------------------------------------------------
    def _held(self, scope: str) -> bool:
        try:
            session = self.manager.get(cstore.session_of(scope))
        except Exception:
            return False
        return bool(session is not None and getattr(session, "exited", False)
                    and getattr(session, "held_at", None))

    def _ask_responder_alive(self, session: str) -> Optional[bool]:
        """Whether ``session`` can still answer an ask (claunch-m5frn).

        ``True``: running, waiting, or held -- a delivery wakes a held session,
        so it can answer once the daemon types the question into it.
        ``False``: the daemon holds no such session, or it exited with no hold;
        asking it would wait out the ask's whole deadline for nothing.
        ``None``: the roster could not be read, and this pass then says nothing
        -- an unreadable roster must never read as "gone"."""
        from .manager import ManagerError  # local: the manager holds the roster

        name = str(session or "").strip()
        if not name:
            return None
        try:
            s = self.manager.get(name)
        except (ManagerError, KeyError):
            return False
        except Exception:  # noqa: BLE001 - unknown, never "gone"
            return None
        if getattr(s, "exited", True) and not getattr(s, "held_at", None):
            return False
        return True

    def _ask_owner_alive(self, session: str) -> Optional[bool]:
        """Whether ``session`` can answer a ``{owner: true}`` group now.

        Stricter than :meth:`_ask_responder_alive` (claunch-fnu6g E, D7): a
        *held* owner is ``False`` here, not ``True``. A delivery wakes a held
        session for a question it was part of, but the gate asks the tree's
        owner to decide something new at the moment it opens; an owner that is
        not running cannot make that call, and the person should not wait 300 s
        for it. Exited/absent is ``False`` for the same reason; an unreadable
        roster stays ``None`` and says nothing."""
        state = self._ask_responder_alive(session)
        if state is not True:
            return state
        try:
            s = self.manager.get(str(session).strip())
        except Exception:  # noqa: BLE001 - unknown, never "gone"
            return None
        return False if getattr(s, "held_at", None) else True

    def _still_quiet(self, cwd: str, scope: str, now: Optional[float]) -> bool:
        """Whether this pass can skip a slot: the last full pass found it
        quiet (:func:`runtime.quiet_until`) and the time it named has not
        come, its files and the files of the callees its open calls wait on
        are as they were then, its driver is in the same mode (held, or
        live), and :func:`_recheck_after` has not run out.

        A held session has nobody to move its run, so only a write elsewhere
        (an answer, a receipt) or the clock's own time can, and the first one
        changes the files. A live driver's run moves the same way -- through
        the files -- plus by what the clock keeps in memory for the slot: the
        re-nudge owed after an interval and the MCP liveness check
        (:meth:`_quiet_due_passed`). In 2026-12-07's replay every one of a
        pass's 242 ticks changed nothing, 46 of them live runs costing 95% of
        the tick time (claunch-1jy63.6, claunch-lrt95.8)."""
        key = (cwd, scope)
        seen = self._quiet.get(key)
        if seen is None:
            return False
        files, at, mode, driver, due, callees = seen
        clock_now = time.time() if now is None else float(now)
        if clock_now - at >= _recheck_after(cwd, scope) or clock_now >= due:
            return False
        held = self._held(scope)
        if mode == "held":
            if not held:
                return False
        elif held or self._live(scope) is None:
            return False
        elif self._quiet_due_passed(key, driver, clock_now):
            return False
        return (_slot_files(cwd, scope) == files
                and all(_slot_files(c, s) == f for c, s, f in callees))

    def _renudge_floor(self) -> float:
        """The shortest wait any re-nudge can have under the current config
        (:meth:`_renudge_wait_seconds` lengthens a repeat, never shortens the
        first), so a skip never outlasts the one it owes."""
        base = self._renudge_interval_seconds()
        if base <= 0:
            return math.inf
        try:
            from . import delivery_strategy

            entry = delivery_strategy.notice_entry("cflow2_renudge") or {}
            backoff = entry.get("backoff") if entry.get("mode") == "immediate" else None
            if backoff:
                return min(base, float(backoff["base"]), float(backoff["max"]))
        except Exception:  # noqa: BLE001 - unreadable config: tick, never skip long
            return 0.0
        return base

    def _quiet_due_passed(self, key: Tuple[str, str], driver: str,
                          clock_now: float) -> bool:
        """Whether the clock's own memory owes a live driver's slot a tick by
        now: a re-nudge whose interval ran out (:meth:`_renudge_once`), or an
        MCP liveness check past :data:`MCP_LIVENESS_AFTER` whose driver has
        not called in since (:meth:`_mcp_liveness`). Read every pass, so a
        config change applies at once."""
        last = self._driver_nudged.get(key)
        if last is not None and key not in self._driver_nudge_done:
            if clock_now - last >= self._renudge_floor():
                return True
        seen = self._mcp_since.get(key)
        if (self.mcp_idle is not None and seen is not None
                and self._mcp_told.get(key) != seen[0]
                and clock_now - seen[1] >= MCP_LIVENESS_AFTER):
            try:
                idle = self.mcp_idle(cstore.session_of(driver))
            except Exception:  # noqa: BLE001 - unknown: let the tick judge
                return True
            if idle is None or float(idle) >= MCP_LIVENESS_AFTER:
                return True
        from . import session_state

        if session_state.has_run_wait_reset(cstore.session_of(driver)):
            return True
        stall = self._child_stalls.get(key)
        if stall is not None and not stall.get("told"):
            # a child-stalled notice owed by now, or an idle start not yet
            # taken (the driver's turn ended since the last full pass)
            since = stall.get("since")
            if since is None:
                if self._driver_idle(driver):
                    return True
            elif clock_now - float(since) >= self._child_stall_seconds():
                return True
        return False

    def _note_quiet(self, cwd: str, scope: str, now: Optional[float]) -> None:
        """After a full pass over a slot whose driver is held or live:
        remember it while :func:`runtime.quiet_until` dates its next move --
        with that time and the files of the callees its open calls wait on
        (:func:`runtime.call_slots`). The files are
        read before the run, so a write landing in between makes the next
        pass a full one. A live driver's slot is not remembered while the
        tick acts on something outside the run's files: a trigger, an unsent
        masked failure or fork stop, a cancelled delegation whose child has
        not been ended, or a lost child being watched."""
        held = self._held(scope)
        if not held and self._live(scope) is None:
            return
        files = _slot_files(cwd, scope)
        if files is None:
            return
        st = cstore.RunStore(cwd, scope)
        if not st.exists():
            return
        state = st.load_state()
        if cstore.recovery_held(state):
            return
        if not held and (state.get("triggers")
                         or runtime.masked_failures_unsent(state)
                         or runtime.fork_stop_requested(state)
                         or _cancelled_child_unended(state)
                         or any(st.receipts_dir.glob("*.lost.json"))):
            return
        run = runtime.Run.load(st, now)
        due = runtime.quiet_until(run)
        if due is None:
            return
        callees = []
        for ccwd, cscope in runtime.call_slots(run):
            cfiles = _slot_files(ccwd, cscope)
            if cfiles is None:
                return
            callees.append((ccwd, cscope, cfiles))
        driver = str(state.get("driver") or "") or _name(scope)
        self._quiet[(cwd, scope)] = (files, time.time() if now is None else float(now),
                                     "held" if held else "live", driver, due,
                                     tuple(callees))

    def tick_slot(self, cwd: str, scope: str, now: Optional[float],
                  notices: List[Notice], probe_now: bool = False) -> None:
        st = cstore.RunStore(cwd, scope)
        first = st.load_state()
        if cstore.recovery_held(first):
            return
        if first.get("triggers"):
            # Before the liveness check: a trigger recorded as the run
            # finished (a leave of the last node) is still performed.
            self._claim(cwd, scope, first)
        # Before the liveness check: an abort cancels its delegations as it
        # ends the run, and their children are still running.
        self._end_cancelled_children(cwd, scope, first)
        if runtime.masked_failures_unsent(first) or runtime.fork_stop_requested(first):
            # also after the run ended: the end is what cancelled the fork,
            # and a failure passed on as ok is still owed its notice (2.17.1)
            self._invoke_watch(cwd, scope, first,
                               str(first.get("driver") or "") or _name(scope))
        if first.get("status") not in runtime.LIVE_STATUSES:
            self._open_delegations.pop((cwd, scope), None)
            self._driver_nudged.pop((cwd, scope), None)
            # The wait's record too: a run started in this slot next reads the
            # same instance ids, and it is owed its own single nudge.
            self._driver_nudge_done.pop((cwd, scope), None)
            self._renudge_step.pop((cwd, scope), None)
            self._landing_notified.pop((cwd, scope), None)
            self._landing_check_at.pop((cwd, scope), None)
            self._mcp_since.pop((cwd, scope), None)
            self._mcp_told.pop((cwd, scope), None)
            self._child_stalls.pop((cwd, scope), None)
            from . import session_state as _ss
            _ss.clear_run_wait(cstore.session_of(scope), scope)
            # and off the file at once: the 7-day TTL is only for what this
            # never reaches (claunch-trh9f.5)
            self._save_renudge()
            self._batch_told.pop((cwd, scope), None)
            if first.get("release_pending"):
                # a resource-table release its last save could not write
                # (docs 2.17.2): a finished run has no tick of its own
                runtime.retry_release_pending(cwd, scope, now)
            if (first.get("next_round") or {}).get("auto") and not self.stop.is_set():
                started = runtime.start_next_round(cwd, scope, now)
                if started:
                    notices.append((cwd, started.get("driver") or _name(scope), round_block(started)))
            return
        probe = self._probe if self.probe_runner is not None else None
        clock_now = time.time() if now is None else float(now)
        # a parked wait entered before this boot looks again once: what would
        # have ended it may have been lost while the daemon was down
        unparked = runtime.wake_parked(self.boot_at, now, cwd=cwd, scope=scope)
        payload = runtime.wait_tick(now, probe, cwd=cwd, scope=scope, probe_now=probe_now)
        if unparked and not payload.get("ticked"):
            # the move was wake_parked's: the driver is told as for a tick
            payload["ticked"] = len(unparked)
        # Time moves somebody else's call applied since the last pass (a CLI
        # ``cflow2 status`` from another session, a parent's flow_select, this
        # daemon's asks.tick or web API): wait_tick found nothing left to move,
        # but the driver has not seen them either (claunch-2ybw3.15). Taken
        # every pass so a record never outlives the move it reports; told once
        # with the tick's own moves, never twice.
        unseen = runtime.take_unseen_moves(cwd=cwd, scope=scope, now=now)
        if unseen and not payload.get("ticked"):
            payload["ticked"] = unseen
        told = False
        if payload.get("ticked") and _waits_on_driver(payload):
            notices.append((cwd, payload.get("driver") or _name(scope), moved_block(scope, payload)))
            told = True
        elif self._delegation_closed(cwd, scope, first) and _waits_on_driver(payload):
            notices.append((cwd, payload.get("driver") or _name(scope),
                            moved_block(scope, payload, why=WHY_DELEGATION)))
            told = True
        told = self._batch_open(cwd, scope, payload, clock_now, notices, told)
        self._renudge(cwd, scope, payload, clock_now, notices, told)
        try:
            self._child_stall(cwd, scope, payload, clock_now, notices)
        finally:
            self._save_renudge()                 # same file as the re-nudge
        self._mcp_liveness(cwd, scope, payload, clock_now)
        # Taken now, not only at the end of the pass: a step below that raises
        # would leave the old set, and every later pass would announce the
        # same closed delegation again.
        self._open_delegations[(cwd, scope)] = _open_delegations(first)
        self._claim_restarts(cwd, scope, now, notices)
        # Every notice this pass types goes to the run's driver, and the scope
        # slot's name is only the fallback — the same recipient the notices
        # above use. A child session driving a run whose scope names the
        # parent's slot is a different name, and a notice addressed to the
        # slot is dropped by _deliver without a trace (claunch-uvjrw,
        # claunch-emft6).
        driver = str(payload.get("driver") or "") or _name(scope)
        for text in asks.tick(cwd=cwd, scope=scope, now=now, pool_fn=self.ask_pool,
                              deliver_fn=self.ask_deliver,
                              alive_fn=self._ask_responder_alive,
                              owner_alive_fn=self._ask_owner_alive):
            notices.append((cwd, driver, text))
        for v in runtime.monitors_tick(now, probe, cwd=cwd, scope=scope):
            if v["action"] in (runtime.MON_NOTIFY, runtime.MON_HALT):
                notices.append((cwd, driver, monitor_block(scope, v)))
        self._watch_collections(cwd, scope, now)
        self._watch_lost(cwd, scope)
        state = st.load_state()
        self._tree_cards(cwd, scope, state, driver)
        if runtime.masked_failures_unsent(state) or runtime.fork_stop_requested(state):
            # what this pass's moves cancelled or passed on
            self._invoke_watch(cwd, scope, state, driver)
        if state.get("status") not in runtime.LIVE_STATUSES:
            self._open_delegations.pop((cwd, scope), None)
            return
        self._open_delegations[(cwd, scope)] = _open_delegations(state)
        halted = _halted(state)
        for did, rec in (state.get("delegations") or {}).items():
            if self.stop.is_set():
                return
            if rec.get("status") not in runtime.OPEN_DELEGATION:
                continue
            ex = rec.get("executor")
            if ex in ir.REMOVED_EXECUTORS:
                self._removed(cwd, scope, did, rec)
            elif ex in ir.SESSION_EXECUTORS:
                self._session(cwd, scope, did, rec, clock_now, notices, halted,
                              driver=driver)
            elif ex == ir.EXEC_SUBAGENT:
                self._budget(cwd, scope, did, rec, clock_now, notices, driver=driver)
        if runtime.fork_calls_pending(state):
            self._fork_calls(cwd, scope, state, notices, halted, clock_now)

    # -- fork-mode calls (docs 2.12.2, claunch-8t5r0.2) ----------------------
    def _call_fork_refusal(self, driver: str) -> str:
        """Why the driver of a fork-mode call cannot be quick-forked now:
        not live, a harness with no conversation to copy, a quick-fork
        itself, too little context left (the same gate a fork delegation
        passes, :meth:`_fork_refused`)."""
        session = self._live(driver)
        if session is None:
            return f"no live session {driver!r} to quick-fork"
        why = cflow2_exec.harness_fork_refusal(session)
        if why:
            return why
        return cflow2_exec.fork_refusal(session, min_left=self._fork_min(),
                                        left=self.context_left)

    def _fork_queue_max(self) -> float:
        """``cflow2_fork_queue_max``: the longest a fork-mode call waits for a
        place in its session's fork pool before it runs inline (DECISION A)."""
        try:
            value = store.daemon_config().get("cflow2_fork_queue_max")
        except Exception:  # noqa: BLE001 - a broken config keeps the default
            value = None
        try:
            return max(0.0, float(DEFAULT_FORK_QUEUE_MAX if value is None else value))
        except (TypeError, ValueError):
            return float(DEFAULT_FORK_QUEUE_MAX)

    def _fork_callee_max(self) -> float:
        """``cflow2_fork_callee_max``: the longest a fork-mode call may stand
        on a live copy before the clock stops it and runs the callee inline
        (claunch-i4fne). 0 or less disables the cap."""
        try:
            value = store.daemon_config().get("cflow2_fork_callee_max")
        except Exception:  # noqa: BLE001 - a broken config keeps the default
            value = None
        try:
            return max(0.0, float(DEFAULT_FORK_CALLEE_MAX if value is None else value))
        except (TypeError, ValueError):
            return float(DEFAULT_FORK_CALLEE_MAX)

    def _fork_started_epoch(self, fork: Dict[str, Any]) -> Optional[float]:
        """When the call's fork copy started: the numeric record, or the
        ISO ``started`` older runs wrote."""
        ts = fork.get("started_ts")
        if isinstance(ts, (int, float)):
            return float(ts)
        return _epoch(fork.get("started"))

    def _callee_live(self, nested: Dict[str, Any]) -> bool:
        """Whether the call's callee run is still live (a finished callee's
        result is already on its way back)."""
        try:
            callee = cstore.RunStore(nested.get("cwd"), nested.get("scope")).load_state()
        except (cstore.StoreError, OSError):
            return False
        return callee.get("status") in runtime.LIVE_STATUSES

    def _callee_driver_stale(self, nested: Dict[str, Any], copy: str,
                             since: Optional[float], now: float) -> Optional[str]:
        """Why the callee journal says its driver (the fork copy) cannot drive
        it, or None (claunch-i4fne).

        The callee clock writes ``driver_mcp_stale`` once a run waited on its
        driver without a ``/mcp`` call (``MCP_LIVENESS_AFTER``). The marker is
        the callee journal's last event and nothing followed it for
        :data:`DRIVER_STALE_GRACE` seconds: a healthy copy would have moved
        the callee. A marker older than this fork is ignored."""
        cwd, scope = nested.get("cwd"), nested.get("scope")
        if not cwd or not scope:
            return None
        try:
            events = cstore.RunStore(cwd, scope).journal_tail(20)
        except (cstore.StoreError, OSError):
            return None
        if not events:
            return None
        last = events[-1]
        if last.get("event") != "driver_mcp_stale":
            return None
        who = str(last.get("driver") or "")
        if who and copy and who != copy:
            return None
        ts = _epoch(last.get("ts"))
        if ts is None or (since is not None and ts < since):
            return None
        silent = now - ts
        if silent < DRIVER_STALE_GRACE:
            return None
        return (f"the fork copy {copy!r} could not drive the callee: the callee "
                f"journal's last event is driver_mcp_stale and nothing followed "
                f"it for {int(silent)}s (grace {int(DRIVER_STALE_GRACE)}s)")

    def _fork_callee_stall(self, copy: str, nested: Dict[str, Any],
                           started: Optional[float], waited: float,
                           now: float) -> Optional[str]:
        """Why the parent should stop ``copy`` and take the callee over, or
        None (claunch-i4fne): the copy held the callee past
        ``cflow2_fork_callee_max``, or the callee's journal reports a stale
        driver past :data:`DRIVER_STALE_GRACE`."""
        limit = self._fork_callee_max()
        if limit > 0 and waited >= limit:
            return (f"the fork copy {copy!r} kept the callee for {int(waited)}s "
                    f"without finishing (cap {int(limit)}s)")
        return self._callee_driver_stale(nested, copy, started, now)

    def _fork_pool_admit(self, cwd: str, rec: Dict[str, Any], driver: str,
                         now: float) -> Tuple[str, str]:
        """Whether fork-mode call ``rec`` takes a place in the pool
        ``quick_fork:<driver>`` now: ``("fork", "")``, ``("wait", why)`` or
        ``("inline", why)`` (docs 2.17.1, DECISION A).

        The pool holds :data:`FORK_POOL_CAPACITY` running fork calls of one
        driver session, counted over every run in ``cwd``; the queued calls
        take the free places oldest first (``queued_ts``). A call waits at
        most ``min(queue_max, cflow2_fork_queue_max)`` seconds -- a call
        without ``queue_max`` (a task's ``fork_calls`` without one) waits the
        daemon's value, 0 runs inline at once when the pool is full.

        The one place this rule lives: .11.3이 이 판정을 자원 표
        (``cflow2_pools``)로 옮긴다."""
        running, queued = 0, []
        for sc in cstore.list_scopes(cwd):
            try:
                st = cstore.RunStore(cwd, sc).load_state()
            except (cstore.StoreError, OSError):
                continue
            if st.get("status") not in runtime.LIVE_STATUSES:
                continue
            for other in runtime.fork_calls_pending(st):
                who = str(other.get("driver") or st.get("driver") or "") or _name(sc)
                if who != driver:
                    continue
                status = (other.get("fork") or {}).get("status")
                if status == runtime.FORK_RUNNING:
                    running += 1
                elif status == runtime.FORK_QUEUED:
                    queued.append((float((other.get("fork") or {}).get("queued_ts") or 0.0),
                                   sc, str(other.get("id") or "")))
        free = FORK_POOL_CAPACITY - running
        mine = (float((rec.get("fork") or {}).get("queued_ts") or 0.0),
                str(rec.get("_scope") or ""), str(rec.get("id") or ""))
        ahead = sum(1 for q in queued if q < mine)
        if free > ahead:
            return "fork", ""
        limit = self._fork_queue_max()
        if rec.get("queue_max") is not None:
            limit = min(limit, max(0.0, float(rec["queue_max"])))
        # a call queued before queue_ts was recorded counts from its first wait
        since = mine[0] or float(((rec.get("fork") or {}).get("pool_wait") or {})
                                 .get("since_ts") or 0.0)
        waited = now - since if since else 0.0
        if waited >= limit:
            return "inline", (f"fork pool quick_fork:{driver} full "
                              f"({running}/{FORK_POOL_CAPACITY} running) for {int(limit)}s")
        return "wait", (f"fork pool quick_fork:{driver} full "
                        f"({running}/{FORK_POOL_CAPACITY} running); waits up to {int(limit)}s")

    def _invoke_watch(self, cwd: str, scope: str, state: Dict[str, Any], driver: str) -> None:
        """An ``invoke`` callee failure passed on as an empty ``ok`` is filed
        once as a warning notification (DECISION C), and the fork copy of a
        call its block cancelled is ended."""
        for rec in runtime.masked_failures_unsent(state):
            mf = rec.get("masked_fail") or {}
            reason = (f"invoke {rec.get('procedure')}"
                      f"{' (' + str(rec['handle']) + ')' if rec.get('handle') else ''}: "
                      f"callee {mf.get('outcome')} passed on as ok (fail: value): "
                      f"{mf.get('reason')}")
            try:
                from . import spawn_events

                spawn_events.report(driver, kind="invoke_fail", reason=reason,
                                    site="cflow2 invoke", procedure=rec.get("procedure"),
                                    call=rec.get("id"), run_scope=scope)
            except Exception:  # noqa: BLE001 - the notice must not stop the tick
                log.exception("cflow2 invoke failure event")
            try:
                runtime.masked_failure_notified(str(rec.get("id")), cwd=cwd, scope=scope)
            except (runtime.FlowError, cstore.StoreError) as exc:
                log.warning("cflow2 invoke %s/%s notified: %s", scope, rec.get("id"), exc)
        for rec in runtime.fork_stop_requested(state):
            copy = str((rec.get("fork") or {}).get("session") or "")
            who = str(rec.get("driver") or driver or "")
            try:
                if copy and self._live(copy) is not None:
                    self.kill_child(who, copy)
            except Exception:  # noqa: BLE001 - a failed kill is retried next pass
                log.exception("cflow2 cancelled fork %s", copy)
                continue
            try:
                runtime.fork_stopped(str(rec.get("id")), cwd=cwd, scope=scope)
            except (runtime.FlowError, cstore.StoreError) as exc:
                log.warning("cflow2 fork stop %s/%s: %s", scope, rec.get("id"), exc)

    def _fork_calls(self, cwd: str, scope: str, state: Dict[str, Any],
                    notices: List[Notice], halted: bool,
                    now: Optional[float] = None) -> None:
        clock_now = time.time() if now is None else float(now)
        for rec in runtime.fork_calls_pending(state):
            if self.stop.is_set():
                return
            fork = rec.get("fork") or {}
            cid = str(rec.get("id") or "")
            driver = str(rec.get("driver") or state.get("driver") or "") or _name(scope)
            if fork.get("status") == runtime.FORK_QUEUED:
                if halted:
                    continue
                why = self._call_fork_refusal(driver)
                if not why:
                    verdict, pool_why = self._fork_pool_admit(
                        cwd, {**rec, "_scope": scope}, driver, clock_now)
                    if verdict == "wait":
                        if not fork.get("pool_wait"):
                            try:
                                runtime.call_pool_waiting(cid, pool_why, cwd=cwd, scope=scope,
                                                          now=clock_now)
                            except (runtime.FlowError, cstore.StoreError) as exc:
                                log.warning("cflow2 call %s/%s pool wait: %s", scope, cid, exc)
                        continue
                    why = pool_why if verdict == "inline" else ""
                if not why:
                    try:
                        copy = self.fork(driver, cflow2_exec.call_fork_body(
                            rec, cwd=cwd, scope=scope, driver=driver))
                    except Exception as exc:  # noqa: BLE001 - every refusal falls back
                        why = f"quick-fork failed: {exc}"
                    else:
                        try:
                            runtime.call_forked(cid, copy, cwd=cwd, scope=scope, now=clock_now)
                        except (runtime.FlowError, cstore.StoreError) as exc:
                            log.warning("cflow2 call %s/%s fork %s: %s", scope, cid, copy, exc)
                        continue
                self._call_fallback(cwd, scope, rec, driver, why, notices, clock_now)
            elif fork.get("status") == runtime.FORK_RUNNING:
                copy = str(fork.get("session") or "")
                if not copy:
                    continue
                nested = rec.get("nested") or {}
                started = self._fork_started_epoch(fork)
                waited = clock_now - started if started is not None else 0.0
                stop = fork.get("stopping") or {}
                if stop:
                    # A stop was already asked for (a cap or a stale driver):
                    # the callee's driver moves only after the copy is gone
                    # (claunch-i4fne), and only while the callee still needs
                    # one -- a callee that finished while the copy was being
                    # stopped has its result on its way back, as in the
                    # ordinary branch below (claunch-e2yov).
                    if self._live(copy) is None:
                        if not self._callee_live(nested):
                            continue  # finished: the result is on its way back
                        self._call_fallback(
                            cwd, scope, rec, driver, str(stop.get("why") or ""),
                            notices, clock_now, waited=waited, copy_exited=True)
                    elif (clock_now - float(stop.get("requested_ts") or clock_now)
                          >= CALLEE_STOP_GRACE):
                        try:
                            failed = bool(runtime.fork_call_stop_failed(
                                cid, cwd=cwd, scope=scope, now=clock_now))
                        except (runtime.FlowError, cstore.StoreError) as exc:
                            log.warning("cflow2 call %s/%s stop failed: %s", scope, cid, exc)
                            failed = False
                        if failed:
                            notices.append((cwd, driver,
                                            fork_copy_stop_failed_block(scope, rec, fork)))
                    continue
                if self._live(copy) is None:
                    if not self._callee_live(nested):
                        continue  # finished: the result is on its way back
                    self._call_fallback(
                        cwd, scope, rec, driver,
                        f"the fork session {copy!r} ended before the callee finished", notices,
                        clock_now, waited=waited)
                    continue
                if not self._callee_live(nested):
                    continue  # finished: the result is on its way back
                cause = self._fork_callee_stall(copy, nested, started, waited, clock_now)
                if not cause:
                    continue
                try:
                    recorded = runtime.fork_call_stopping(cid, cause, waited=waited,
                                                          cwd=cwd, scope=scope,
                                                          now=clock_now)
                except (runtime.FlowError, cstore.StoreError) as exc:
                    log.warning("cflow2 call %s/%s stop %s: %s", scope, cid, copy, exc)
                    continue
                if not recorded:
                    continue  # the call closed between the pass's read and now
                try:
                    self.kill_child(driver, copy)
                except Exception:  # noqa: BLE001 - a failed kill is retried next pass
                    log.exception("cflow2 fork copy %s could not be stopped", copy)
                if self._live(copy) is None:
                    self._call_fallback(cwd, scope, rec, driver, cause, notices,
                                        clock_now, waited=waited, copy_exited=True)

    def _call_fallback(self, cwd: str, scope: str, rec: Dict[str, Any], driver: str,
                       why: str, notices: List[Notice],
                       now: Optional[float] = None, *,
                       waited: Optional[float] = None,
                       copy_exited: Optional[bool] = None) -> None:
        """A fork-mode call goes inline: recorded on the call (the session
        card and header read it from the rail), typed into the driver, and
        filed as a warning notification event (spawn_events). ``waited`` and
        ``copy_exited`` go into the journal so a later reader can see how long
        the fork stood and that its copy was gone before the driver moved
        (claunch-i4fne)."""
        cid = str(rec.get("id") or "")
        try:
            runtime.call_fork_fallback(cid, why, cwd=cwd, scope=scope, now=now,
                                       waited=waited, copy_exited=copy_exited)
        except (runtime.FlowError, cstore.StoreError) as exc:
            log.warning("cflow2 call %s/%s fallback: %s", scope, cid, exc)
            return
        with self._lock:
            self.results.append({"call": cid, "result": "fallback", "error": why})
        notices.append((cwd, driver, call_fallback_block(scope, rec, why)))
        try:
            from . import spawn_events

            spawn_events.report(driver, kind="fallback", reason=why,
                                site="cflow2 sub procedure fork",
                                procedure=rec.get("procedure"), call=cid, run_scope=scope)
        except Exception:  # noqa: BLE001 - the notice must not stop the tick
            log.exception("cflow2 call fallback event")

    def _delegation_closed(self, cwd: str, scope: str, state: Dict[str, Any]) -> bool:
        """Whether a delegation open at the end of the last pass is closed now.

        ``state`` is read before this pass moves anything, so a delegation
        this pass closes (a child receipt submitted below) is seen by the next
        one. The first pass over a slot has nothing to compare and says no.

        An id that is still open counts as open even when its executor changed:
        a session delegation whose spawn was refused is rerouted to a sub-agent
        and stays ``pending``, and announcing that as "a delegated node
        returned" tells the driver the opposite of what happened
        (claunch-7u8as)."""
        before = self._open_delegations.get((cwd, scope))
        if not before:
            return False
        open_now = {did for did, rec in (state.get("delegations") or {}).items()
                    if rec.get("status") in runtime.OPEN_DELEGATION}
        return bool(before - open_now)

    # -- driver re-nudge (claunch-slia4.1) ------------------------------------

    def _renudge_interval_seconds(self) -> float:
        if self.renudge_interval is not None:
            return float(self.renudge_interval)
        try:
            return float(store.daemon_config().get("cflow2_renudge_interval",
                                                   DEFAULT_RENUDGE_INTERVAL))
        except Exception:  # noqa: BLE001 - a broken config must not stop the tick
            return DEFAULT_RENUDGE_INTERVAL

    def _renudge_wait_seconds(self, key: Tuple[str, str],
                              payload: Dict[str, Any]) -> Tuple[float, int]:
        """``(interval, step)`` for the re-nudge of the wait ``payload`` shows.

        Without a backoff (``notice_delivery.kinds.cflow2_renudge.backoff``,
        the default) every wait waits ``cflow2_renudge_interval``. With one
        (claunch-2ybw3.7), the first wait still does, and each re-nudge whose
        wait is the same nodes in the same run state as the last one's waits
        one step longer: ``min(base * factor**step, max)`` -- 600, 1200, 2400,
        3000 seconds with ``{base: 600, factor: 2, max: 3000}``. "The same
        nodes" ignores the visit on the instance ids, so a node a timer loops
        back into is still the same wait; "the same state" is
        :func:`_state_mark`, so an answered ask, a new collection item or a
        start input written starts over at step 0.
        """
        base_interval = self._renudge_interval_seconds()
        try:
            from . import delivery_strategy

            entry = delivery_strategy.notice_entry("cflow2_renudge") or {}
        except Exception:  # noqa: BLE001 - a broken config keeps the interval
            log.exception("cflow2 re-nudge backoff config unreadable")
            entry = {}
        backoff = entry.get("backoff") if entry.get("mode") == "immediate" else None
        if not backoff or base_interval <= 0:
            return base_interval, 0
        prev = self._renudge_step.get(key)
        labels = _wait_labels(payload)
        step = 0
        if prev is not None and prev[0] == labels and prev[1] == _state_mark(payload):
            step = prev[2] + 1
        if step == 0:
            return base_interval, 0
        return (min(float(backoff["base"]) * float(backoff["factor"]) ** step,
                    float(backoff["max"])), step)

    def _driver_idle(self, scope: str) -> bool:
        """Whether the slot's driver session is idle (a busy driver reaches
        the run itself; a test double without a status read as idle)."""
        try:
            session = self.manager.get(cstore.session_of(scope))
        except Exception:
            return False
        status = getattr(session, "status", None)
        if status is None:
            return True
        try:
            return status() == STATUS_IDLE
        except Exception:  # noqa: BLE001 - a broken session must not spam it
            return False

    def _driver_faulted(self, scope: str) -> bool:
        """Whether the slot's driver is stopped by a session fault right now
        (:mod:`session_fault`: a usage limit, a rejected login, an API status
        error ...). Such a harness answers every typed notice with the same
        fault message, so a re-nudge only fills its screen (claunch-ijot0:
        s29 under a weekly limit got one every ten minutes for eight hours).
        A fault that comes straight back after its window stays held past
        it, twice as long each time (claunch-16j5v, ``holds_notices``).
        """
        try:
            session = self.manager.get(cstore.session_of(scope))
        except Exception:
            return False
        return session_fault.holds_notices(session)

    def _renudge(self, cwd: str, scope: str, payload: Dict[str, Any],
                 clock_now: float, notices: List[Notice], told: bool) -> None:
        """:meth:`_renudge_once`, then the records written to
        :attr:`renudge_store` if they changed (claunch-trh9f.5)."""
        try:
            self._renudge_once(cwd, scope, payload, clock_now, notices, told)
        finally:
            self._save_renudge()

    # -- MCP liveness of a waited-on driver (claunch-5qb5u) ------------------

    def _mcp_liveness(self, cwd: str, scope: str, payload: Dict[str, Any],
                      clock_now: float) -> None:
        """Tell the person once when the driver a run waits on has not called
        ``/mcp`` for :data:`MCP_LIVENESS_AFTER` (claunch-5qb5u).

        A typed re-nudge arriving proves the terminal took the text; it does
        not prove the driver can answer. In the s7458 stall the notices
        landed and the harness's MCP connection was broken for 7h25m, and the
        run showed ``running`` the whole time. The clock therefore reads the
        endpoint's idle age (``mcp_idle``) for a driver the run is waiting on,
        records what it saw as ``driver_mcp_stale`` in the journal, and leaves
        one card on the driver's session -- the door
        :meth:`landing_wait_notices` uses for a person -- once per wait.

        The age is only trusted once the wait itself has stood the threshold,
        so a session that was just spawned (no MCP session yet, ``None``) is
        not reported before a healthy harness would have called in. ``None``
        after that is stale: this daemon holds no MCP session for the driver.
        """
        key = (cwd, scope)
        if self.mcp_idle is None or not _waits_on_driver(payload, standby=False):
            self._mcp_since.pop(key, None)
            self._mcp_told.pop(key, None)
            return
        identity = _wait_identity(payload)
        seen = self._mcp_since.get(key)
        if seen is None or seen[0] != identity:
            seen = (identity, clock_now)
            self._mcp_since[key] = seen
        if clock_now - seen[1] < MCP_LIVENESS_AFTER:
            return
        if self._mcp_told.get(key) == identity:
            return  # this wait already told its person; never repeat it
        if self._driver_faulted(scope):
            # A fault (a usage limit, a rejected login) is a known reason the
            # driver cannot answer; "the MCP connection looks dead" would
            # point the person at the wrong thing. The fault label already
            # says it (session_fault, claunch-ijot0).
            return
        driver = str(payload.get("driver") or "") or _name(scope)
        try:
            idle = self.mcp_idle(cstore.session_of(driver))
        except Exception:  # noqa: BLE001 - a broken reader is not a finding
            return
        if idle is not None and float(idle) < MCP_LIVENESS_AFTER:
            return
        self._mcp_told[key] = identity
        waited = max(0, int(clock_now - seen[1]))
        with contextlib.suppress(Exception):
            # ``runtime.note`` drops None fields, so the absence of an MCP
            # session is recorded as a value (``mcp_session: false``) and the
            # age only when there is one -- a reader never has to infer it.
            runtime.note("driver_mcp_stale", cwd=cwd, scope=scope, driver=driver,
                         mcp_session=idle is not None,
                         idle_seconds=None if idle is None else round(float(idle), 1),
                         waited_seconds=waited, threshold=MCP_LIVENESS_AFTER,
                         detail="the run waits on a driver with no /mcp call to "
                                "this daemon within the threshold; a typed notice "
                                "says the text arrived, not that the driver can answer")
        try:
            session = self.manager.get(cstore.session_of(driver))
        except Exception:  # noqa: BLE001 - no session, no card
            session = None
        if session is None or not hasattr(session, "notify"):
            return
        last = ("this daemon has seen no /mcp call" if idle is None
                else f"last /mcp {int(float(idle)) // 60}분 전")
        text = (f"MCP 연결 의심 — 드라이버 {driver}가 {last}. "
                f"런 {scope}이(가) {waited // 60}분째 이 세션을 기다린다. "
                "대화가 안 되면 CLAUNCH_MCP_TOKEN으로 같은 /mcp를 직접 호출하라.")
        try:
            session.notify(text, ttl=120.0, level="warn")
        except Exception:  # noqa: BLE001 - a failed card is not a failed pass
            log.exception("cflow2 clock: MCP liveness card for %r failed", driver)
            return
        log.info("cflow2 clock: driver %r has no /mcp use for %s s; the person was told",
                 driver, "unknown" if idle is None else int(float(idle)))

    # -- re-nudge records across restarts (claunch-trh9f.5) ------------------

    @staticmethod
    def _slot_key(key: Tuple[str, str]) -> str:
        return json.dumps([key[0], key[1]])

    def _load_renudge(self, now: Optional[float] = None) -> None:
        """Read the records :meth:`_save_renudge` wrote. A file that is
        missing starts empty; one that cannot be read or parsed starts empty
        too, with one log line -- the clock must start either way, and the
        cost of an empty record is one more nudge per wait."""
        path = self.renudge_store
        if path is None:
            return
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning("cflow2 re-nudge records %s unreadable (%s); starting empty", path, exc)
            return
        try:
            doc = json.loads(raw)
            slots = doc["slots"]
            if not isinstance(slots, dict):
                raise TypeError("slots is not an object")
            at = time.time() if now is None else float(now)
            for k, rec in slots.items():
                cwd, scope = json.loads(k)
                key = (str(cwd), str(scope))
                nudged = rec.get("nudged")
                if nudged is not None:
                    nudged = float(nudged)
                    if at - nudged > RENUDGE_STORE_TTL:
                        continue
                    self._driver_nudged[key] = nudged
                if rec.get("done") is not None:
                    self._driver_nudge_done[key] = tuple(str(x) for x in rec["done"])
                step = rec.get("step")
                if step is not None:
                    labels, mark, n = step
                    self._renudge_step[key] = (tuple(str(x) for x in labels), str(mark), int(n))
                stall = rec.get("stall")
                if stall is not None:
                    since = stall.get("since")
                    since = None if since is None else float(since)
                    if since is not None and at - since > RENUDGE_STORE_TTL:
                        continue
                    self._child_stalls[key] = {
                        "wait": tuple(str(x) for x in stall["wait"]),
                        "since": since, "told": bool(stall.get("told")),
                        # measured on from the stored start (claunch-tb1ux)
                        "restored": since is not None}
        except Exception as exc:  # noqa: BLE001 -- any damage: start empty
            log.warning("cflow2 re-nudge records %s damaged (%s); starting empty", path, exc)
            self._driver_nudged.clear()
            self._driver_nudge_done.clear()
            self._renudge_step.clear()
            self._child_stalls.clear()
            return
        self._renudge_saved = self._renudge_doc()

    def _renudge_doc(self) -> str:
        keys = (set(self._driver_nudged) | set(self._driver_nudge_done)
                | set(self._renudge_step) | set(self._child_stalls))
        slots: Dict[str, Dict[str, Any]] = {}
        for key in sorted(keys):
            step = self._renudge_step.get(key)
            done = self._driver_nudge_done.get(key)
            stall = self._child_stalls.get(key)
            slots[self._slot_key(key)] = {
                "nudged": self._driver_nudged.get(key),
                "done": list(done) if done is not None else None,
                "step": [list(step[0]), step[1], step[2]] if step is not None else None,
                "stall": ({"wait": list(stall["wait"]), "since": stall.get("since"),
                           "told": bool(stall.get("told"))}
                          if stall is not None else None),
            }
        return json.dumps({"v": 1, "slots": slots}, sort_keys=True)

    def _save_renudge(self) -> None:
        """Write the records when they changed since the last write. A
        failed write is logged and retried at the next change; it never
        stops the tick."""
        path = self.renudge_store
        if path is None:
            return
        doc = self._renudge_doc()
        if doc == self._renudge_saved:
            return
        try:
            dest = Path(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(doc, encoding="utf-8")
            atomic.replace(tmp, dest)
        except OSError as exc:
            log.warning("cflow2 re-nudge records %s not written: %s", path, exc)
            return
        self._renudge_saved = doc

    def _renudge_once(self, cwd: str, scope: str, payload: Dict[str, Any],
                      clock_now: float, notices: List[Notice], told: bool) -> None:
        """Tell a run's driver once more when the run has waited on it past the
        re-nudge interval -- once per wait, never repeatedly (claunch-slia4.1,
        claunch-3sen5).

        A choose has no wait to fire, so ``ticked`` stays 0 and the run is
        silent from its entry -- the s1308 stuck. The interval starts at the
        wait's first sight (or at any notice above, which is fresh context for
        the driver) and stops when the run stops waiting on its driver, so a
        resolved choose or a finished run cannot be nudged about again.

        The nudge is owed once for a given wait. A driver that does not pick
        the run up is left alone: repeating the same block every interval only
        filled its terminal, and the typed text also reset
        ``Session.quiet_for``, so the idle hold could never free the session
        (s1249 got one every ten minutes for six hours). A wait that is
        actually a different one -- another task, another choose, another
        sub-agent delegation (``_wait_identity``) -- clears the record and
        earns its own single nudge.

        A busy driver is skipped without spending the interval: when its turn
        ends, the next pass nudges at once if the wait is already that old. A
        driver in an active session fault is skipped the same way, so the
        first pass after the fault's window (a usage limit's reset) tells it
        once and the run picks up again (claunch-ijot0)."""
        key = (cwd, scope)
        # A standby task (a standing intake loop) is waiting for events, not
        # on its driver: it is never re-nudged (claunch-trh9f.5).
        if not _waits_on_driver(payload, standby=False):
            self._driver_nudged.pop(key, None)
            self._driver_nudge_done.pop(key, None)
            self._renudge_step.pop(key, None)
            return
        identity = _wait_identity(payload)
        if told:
            # A real notice just went out: fresh context for the driver, and
            # this wait's one nudge is still owed, counted from now. The
            # backoff starts over too: the run told its driver something.
            self._driver_nudged[key] = clock_now
            self._driver_nudge_done.pop(key, None)
            self._renudge_step.pop(key, None)
            return
        done = self._driver_nudge_done.get(key)
        if done is not None and done != identity:
            # The wait the last nudge was about is gone (a task reported, a
            # choose picked, a delegation submitted). A new wait, its own
            # interval, one nudge.
            self._driver_nudged[key] = clock_now
            self._driver_nudge_done.pop(key, None)
            return
        if done is not None:
            return  # this wait already had its one nudge; stay quiet
        last = self._driver_nudged.get(key)
        if last is None:
            self._driver_nudged[key] = clock_now
            return
        interval, step = self._renudge_wait_seconds(key, payload)
        if interval <= 0:
            return
        if clock_now - last < interval or not self._driver_idle(scope):
            return
        if self._driver_faulted(scope):
            return
        self._driver_nudged[key] = clock_now
        self._driver_nudge_done[key] = identity
        self._renudge_step[key] = (_wait_labels(payload), _state_mark(payload), step)
        notices.append((cwd, payload.get("driver") or _name(scope),
                        moved_block(scope, payload, why=WHY_NUDGE)))

    # -- child-stalled: tell the parent (claunch-tb1ux) ----------------------

    def _child_stall_seconds(self) -> float:
        """The idle seconds the run-wait publishing keeps measuring for
        (claunch-0d6c2): the one ``session_stall_after`` threshold (the child's
        ``to_parent.stalled.after`` overrides it in ``session_state``). The old
        ``cflow2_child_stall`` keys are not read here any more; 0 when the
        clock was built with an explicit 0 (tests)."""
        if self.child_stall_after is not None:
            return float(self.child_stall_after)
        from . import session_state

        return float(session_state._stall_after())

    def _driver_quiet(self, scope: str) -> Optional[float]:
        """``Session.quiet_for`` of the slot's driver, None when unknown."""
        try:
            session = self.manager.get(cstore.session_of(scope))
            quiet = getattr(session, "quiet_for", None)
            return None if quiet is None else float(quiet())
        except Exception:  # noqa: BLE001 - unknown is not zero
            return None

    def _child_stall(self, cwd: str, scope: str, payload: Dict[str, Any],
                     clock_now: float, notices: List[Notice]) -> None:
        """Publish the run wait a driver sits at for the session state
        summary (``on: run:<wait>``, elapsed) -- claunch-0d6c2.

        The clock used to tell the parent itself (``child-stalled``,
        claunch-tb1ux). Now the parent is told by one default
        implementation in :mod:`session_state`, which reads the wait and its
        elapsed time from here and judges it with the one threshold
        (``session_stall_after``, or the child's ``to_parent.stalled.after``).
        The wait is :func:`_stall_identity` (a task that calls a procedure
        waits on the callee's run, measured at the callee's slot); a busy
        driver, a session holding a window grant or waiting on a declared
        target starts the count over.

        Nothing is appended to ``notices`` here any more (the notices list
        stays in the signature for the tick's call sites)."""
        from . import session_state

        key = (cwd, scope)
        identity = _stall_identity(payload)
        driver = str(payload.get("driver") or "") or _name(scope)
        session_name = cstore.session_of(driver)
        reset_at = session_state.take_run_wait_reset(session_name)
        if not identity:
            self._child_stalls.pop(key, None)
            session_state.clear_run_wait(session_name, scope)
            return
        rec = self._child_stalls.get(key)
        if rec is None or tuple(rec.get("wait") or ()) != identity:
            rec = {"wait": identity, "since": None, "told": False, "restored": False}
            self._child_stalls[key] = rec
        if reset_at is not None and (rec.get("since") is None
                                     or float(rec["since"]) < reset_at):
            # a window-reclaimed signal was sent: the same wait's clock
            # starts over (no second notice for the same event)
            rec["since"] = None
            rec["told"] = False
            rec["restored"] = False
        if not self._driver_idle(scope):
            rec["since"] = None
            rec["restored"] = False
        elif rec.get("since") is None:
            rec["since"] = clock_now
        elif rec.get("restored"):
            # first sight since the record came back from the store
            rec["restored"] = False
            rec["restarted"] = True
            quiet = self._driver_quiet(scope)
            if quiet is not None:
                rec["since"] = min(float(rec["since"]), clock_now - quiet)
        if session_state.latest_state(session_name) in (
                session_state.JOB, session_state.WAITING):
            # A child that runs a job (holds a window grant) or waits on a
            # declared target is not stalled: its quiet terminal is the wait.
            rec["since"] = None
        since = rec.get("since")
        idle_for = 0.0 if since is None else max(0.0, clock_now - float(since))
        names = _wait_names(payload)
        nodes = _wait_nodes(payload)
        issue = _run_issue(cwd, scope, payload)
        session_state.set_run_wait(session_name, {
            "cwd": cwd, "scope": scope, "driver": driver, "wait": list(identity),
            "wait_names": names, "wait_nodes": nodes, "since": since,
            "idle_for": idle_for, "restarted": bool(rec.get("restarted")),
            "issue": issue,
        })
        after = self._child_stall_seconds()
        if after > 0 and since is not None and idle_for >= after and not rec.get("told"):
            rec["told"] = True
            with contextlib.suppress(Exception):
                runtime.note("child_stall_published", cwd=cwd, scope=scope, driver=driver,
                             parent=str(getattr(getattr(self.manager.get(session_name), "sdef", None),
                                                "parent", "") or ""),
                             wait=list(identity), idle_seconds=int(idle_for),
                             restarted=bool(rec.get("restarted")))

    # -- batch windows on an open choose (claunch-1brxe) ---------------------

    def _batch_open(self, cwd: str, scope: str, payload: Dict[str, Any],
                    clock_now: float, notices: List[Notice], told: bool) -> bool:
        """Tell the driver once when a batched option's window opens on a
        choose it has not picked; returns whether a notice is going out.

        A batched option (``batch: {collection, status, size}`` with an
        ``interval``) is a window over a queue other sessions fill: a worker's
        landing request goes into the leader's ``landing`` collection while
        the leader sits at its standby choose. Nothing in the run moves when a
        record arrives -- the choose is the same wait, so ``_renudge`` has
        already spent its one nudge on it -- and a driver the idle hold freed
        is woken only by a notice. The queue then filled, its window opened
        (``size`` reached, or ``interval`` after the oldest arrival) and the
        held leader never heard of it: the request sat unmerged until a person
        noticed (claunch-1brxe, s1297).

        So the window opening is announced like a held choice's would be,
        once per window: a window is the choice instance, the option and the
        oldest waiting record's arrival, so the same batch is not told twice
        and the next one (after a take, or a different oldest record) is.
        Typed to a held driver, :meth:`_deliver` wakes it. A driver in an
        active session fault is skipped (``_renudge``'s rule); the window is
        told on the first pass after the fault."""
        key = (cwd, scope)
        ready = set()
        for choice in payload.get("choices") or []:
            if ir.CHOOSER_AGENT not in set(choice.get("choosers")
                                          or [choice.get("chooser")]) \
                    or choice.get("held"):
                continue
            iid = str(choice.get("instance") or choice.get("id") or "")
            for opt in choice.get("options") or []:
                batch = opt.get("batch") if isinstance(opt, dict) else None
                if not isinstance(batch, dict) or not batch.get("count"):
                    continue
                opens = batch.get("opens_epoch")
                if (batch.get("count") or 0) >= (batch.get("size") or 0) \
                        or opens is None or clock_now >= float(opens):
                    ready.add((iid, str(opt.get("name") or ""), str(batch.get("first_at") or "")))
        before = self._batch_told.get(key, frozenset())
        if not ready:
            self._batch_told.pop(key, None)
            return told
        new = ready - before
        if not new:
            self._batch_told[key] = frozenset(ready)
            return told
        if not told and self._driver_faulted(scope):
            return told
        self._batch_told[key] = frozenset(ready)
        if told:
            return told
        notices.append((cwd, payload.get("driver") or _name(scope),
                        moved_block(scope, payload, why=WHY_BATCH)))
        return True

    # -- restarts (docs 2.2, restart) ----------------------------------------
    def _claim_restarts(self, cwd: str, scope: str, now: Optional[float],
                        notices: List[Notice]) -> None:
        if self.stop.is_set():
            return
        import platform as platform_mod

        system = self.platform or platform_mod.system()
        try:
            actions = runtime.claim_restarts(platform=system, boot=self.boot, cwd=cwd,
                                             scope=scope, now=now)
        except (runtime.FlowError, cstore.StoreError) as exc:
            log.debug("cflow2 restart claim skipped %s/%s: %s", cwd, scope, exc)
            return
        for action in actions:
            notices.append((cwd, action.get("driver") or _name(scope), restart_block(action)))
            if action.get("kind") == "run":
                with self._lock:
                    self.restarts.append((cwd, scope, action))

    def _start_restarts(self) -> None:
        """Run the restarts the last pass claimed, each in its own task (a
        restart may take up to its timeout; the clock keeps ticking)."""
        with self._lock:
            todo, self.restarts = self.restarts, []
        loop = self._loop
        for cwd, scope, action in todo:
            if loop is None:
                continue
            loop.create_task(self._restart_task(cwd, scope, action))

    async def _restart_task(self, cwd: str, scope: str, action: Dict[str, Any]) -> None:
        try:
            for c, name, text in await asyncio.to_thread(self.perform_restart, cwd, scope,
                                                         action):
                self._deliver(c, name, text)
        except Exception:  # noqa: BLE001 - one restart must not stop the clock
            log.exception("cflow2 restart %s/%s failed", cwd, scope)

    def perform_restart(self, cwd: str, scope: str, action: Dict[str, Any]) -> List[Notice]:
        """Run one claimed restart and record it. Blocking. The command runs
        with the driver's ``CLAUNCH_SESSION`` and the RestartClock marker so
        a managed run's restart goes through the web UI's approval gate."""
        session = str(action.get("driver") or _name(scope))
        runner = self.restart_runner
        if runner is None:
            from .cflow_clock import RestartClock

            def runner(c: str, a: Dict[str, Any], sess: str) -> Dict[str, Any]:
                return RestartClock._execute(c, a, sess, instance=paths.instance())
        try:
            result = runner(cwd, action, session)
        except Exception as exc:  # noqa: BLE001 - record it, or the task waits on 'running'
            # until a daemon restart marks it interrupted
            log.exception("cflow2 restart runner raised %s/%s", cwd, scope)
            result = {"exit_code": None, "output": f"restart runner raised: {exc!r}"}
        done = runtime.complete_restart(str(action.get("instance")), str(action.get("token")),
                                        result.get("exit_code"), str(result.get("output") or ""),
                                        cwd=cwd, scope=scope)
        if not done:
            return []
        return [(cwd, done.get("driver") or _name(scope), restart_result_block(done))]

    # -- triggers and collection watch ---------------------------------------
    def _claim(self, cwd: str, scope: str, state: Dict[str, Any]) -> None:
        """Claim the slot's unclaimed (or released) triggers for
        :meth:`run_triggers`; the records stay in the run until completed."""
        if self.stop.is_set():
            return
        try:
            with self._lock:
                held = [t for c, sc, t in self._pending_triggers if c == cwd and sc == scope]
            claimed = runtime.claim_triggers(cwd, scope, boot=self.boot, held=held)
        except (runtime.FlowError, cstore.StoreError) as exc:
            log.debug("cflow2 trigger claim skipped %s/%s: %s", cwd, scope, exc)
            return
        with self._lock:
            for trig in claimed or []:
                key = (cwd, scope, str(trig.get("id") or ""))
                if key in self._pending_triggers:
                    continue
                self._pending_triggers.add(key)
                # The acting session is read when the trigger is performed
                # (runtime.acting_session): a session delegation's child may
                # be spawned after its nested run opened.
                self.claimed.append((cwd, scope, dict(trig), None))

    async def run_triggers(self) -> List[Tuple[str, str, str, bool, str]]:
        """Perform what the last pass claimed, in order, one at a time (a
        slow briefing endpoint delays the next pass; the heartbeat has its
        own thread). Returns ``(cwd, scope, trigger id, performed, detail)``."""
        now = time.monotonic()
        with self._lock:
            todo, self.claimed = self.claimed, []
            due = [k for k, (_, at, _, _) in self._deferred_triggers.items() if at <= now]
            for key in due:
                _, _, trig, driver = self._deferred_triggers.pop(key)
                todo.append((key[0], key[1], trig, driver))
        if not todo:
            return []
        done: List[Tuple[str, str, str, bool, str]] = []
        cwds = await asyncio.to_thread(self.trigger_cwds)
        for cwd, scope, trig, driver in todo:
            if self.stop.is_set():
                # Not performed: the record stays claimed by this boot and
                # the next boot performs it again (docs 2.8, at least once).
                break
            tid = str(trig.get("id") or "")
            self._mark()
            performed, detail = await cflow2_triggers.perform_bounded(
                self.manager, cwd, scope, trig, cwds=cwds, driver=driver,
                facts_fn=self.facts_fn, mesh=self.mesh)
            if not performed and isinstance(detail, cflow2_triggers.Retry):
                attempt = int(trig.get(DEFERRED_KEY) or 0) + 1
                if attempt <= TRIGGER_DEFER_ATTEMPTS:
                    # The trigger named a reason that a later pass can measure
                    # differently: perform it again shortly instead of skipping
                    # (claunch-5dvvn, claunch-bog3f). The record stays claimed;
                    # each wait is journalled so it can be counted afterwards.
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            runtime.defer_trigger, cwd, scope, tid, attempt=attempt,
                            limit=TRIGGER_DEFER_ATTEMPTS, interval=TRIGGER_DEFER_EVERY,
                            reason=str(detail))
                    with self._lock:
                        self._deferred_triggers[(cwd, scope, tid)] = (
                            attempt, time.monotonic() + TRIGGER_DEFER_EVERY,
                            {**trig, DEFERRED_KEY: attempt}, driver)
                    continue
                detail = _retries_spent(detail)
            trig = {k: v for k, v in trig.items() if k != DEFERRED_KEY}
            try:
                await asyncio.to_thread(runtime.complete_trigger, cwd, scope, tid,
                                        performed, detail)
            except Exception:  # noqa: BLE001 - the slot may be gone
                log.exception("cflow2 trigger completion %s/%s/%s failed", cwd, scope, tid)
            with self._lock:
                self._pending_triggers.discard((cwd, scope, tid))
            if cflow2_triggers.is_landing(trig):
                # The request is routed only now, after the node was left: the
                # driver hears where it went, or that nobody holds it
                # (claunch-g0ttr.1 -- a skip used to sit in the journal unseen).
                self._deliver(cwd, driver or _name(scope),
                              landing_block(scope, trig, performed, detail))
            done.append((cwd, scope, tid, performed, detail))
        return done

    def _watch_collections(self, cwd: str, scope: str, now: Optional[float]) -> None:
        """Run the due collection watch probes and apply their exit codes."""
        if self.probe_runner is None:
            return
        clock_now = time.time() if now is None else float(now)
        try:
            due = runtime.watch_due(cwd, scope, clock_now)
        except (runtime.FlowError, cstore.StoreError) as exc:
            log.debug("cflow2 watch skipped %s/%s: %s", cwd, scope, exc)
            return
        for entry in due or []:
            if self.stop.is_set():
                return
            name, key, probe, env, timeout, where = _due_fields(entry)
            code, out = self._probe(probe, where or cwd, timeout, env=env)
            if code == PROBE_TIMED_OUT and out == PROBE_TIMED_OUT_TEXT:
                continue  # over the time limit: skip this round (docs 2.7)
            try:
                runtime.watch_apply(cwd, scope, name, key, code, clock_now)
            except (runtime.FlowError, cstore.StoreError) as exc:
                log.debug("cflow2 watch apply %s/%s %s[%s]: %s", cwd, scope, name, key, exc)

    # -- executors ---------------------------------------------------------
    def _removed(self, cwd: str, scope: str, did: str, rec: dict) -> None:
        """A delegation an old run gave an executor the engine no longer has
        (``headless``, claunch-xjbrh): nothing here runs it, so it moves to
        the node's next executor (``inline`` when none is left)."""
        with contextlib.suppress(runtime.FlowError):
            runtime.delegate_reroute(
                did, f"executor {rec.get('executor')!r} was removed from the engine",
                cwd=cwd, scope=scope)

    def _session(self, cwd: str, scope: str, did: str, rec: dict, now: float,
                 notices: List[Notice], halted: bool = False,
                 driver: str = "") -> None:
        status = rec.get("status")
        st = cstore.RunStore(cwd, scope)
        if status == "queued":
            if halted or self.stop.is_set():
                return
            if self._live(scope) is None:
                runtime.delegate_reroute(
                    did, f"no live session {scope!r} to spawn a child session from",
                    cwd=cwd, scope=scope)
                return
            state = st.load_state()
            fork_parent = None
            if rec.get("executor") == ir.EXEC_FORK:
                # the session that carries the run: its driver, or in a nested
                # run the delegation's assignee -- a fork there is refused as a
                # fork of a fork, never turned into a copy of the origin
                fork_parent = runtime.acting_session(state) or cstore.session_of(scope)
                if self._fork_refused(cwd, scope, did, rec, fork_parent, state, notices):
                    return
            run_id = state.get("run_id")
            runner = {"boot": self.boot, "phase": cflow2_exec.PHASE_SPAWNING,
                      "marker": cflow2_exec.delegation_marker(st, run_id, did)}
            # Persisted before the spawn call (B6): a daemon that dies in
            # between leaves a record the next boot recognises.
            claimed = runtime.delegate_update(
                did, expect=("queued",), cwd=cwd, scope=scope, status="running",
                runner=runner, dispatched_at=now)
            if claimed:
                self._mark()
                self._beat()
                result = cflow2_exec.spawn_session(
                    cwd, scope, did, spawn=self.spawn, find_child=self.find_child,
                    runner=runner, lost=lambda marker: self._remember_lost(st, did, marker),
                    fork=self.fork, fork_parent=fork_parent)
                with self._lock:
                    self.results.append(result)
                # The fallback is journaled by the runtime, but a journal is
                # not a wake-up: before this notice the driver learned nothing
                # and the run sat on a delegation only it can run (claunch-7u8as).
                # The recipient is the run's driver, not the scope slot: a
                # child session driving a run whose scope names the parent's
                # slot would otherwise be told nothing (claunch-emft6).
                if result.get("result") == "rerouted" and (
                        result.get("executor") == ir.EXEC_SUBAGENT
                        or rec.get("executor") == ir.EXEC_FORK):
                    driver = str(state.get("driver") or "") or _name(scope)
                    notices.append((cwd, driver, fallback_block(
                        scope, did, rec.get("label") or rec.get("node") or did,
                        str(result.get("error") or ""),
                        executor=str(result.get("executor") or ir.EXEC_SUBAGENT))))
            return
        if status != "running":
            return
        runner = rec.get("runner") or {}
        if not rec.get("child"):
            # Claimed, child never recorded: the spawn was interrupted (a
            # restart between the claim and the answer) or crashed.
            marker = runner.get("marker")
            found = None
            if marker:
                with contextlib.suppress(Exception):
                    found = self.find_child(cstore.session_of(scope), marker)
            if found:
                cflow2_exec._record_child(cwd, scope, did, found,
                                          dict(runner, boot=self.boot), marker,
                                          adopted="spawn interrupted",
                                          executor=str(rec.get("executor") or ir.EXEC_SESSION))
                return
            if int(rec.get("respawns") or 0) >= 1:
                runtime.delegate_reroute(
                    did, "session spawn was interrupted twice without a child",
                    cwd=cwd, scope=scope)
                return
            runtime.delegate_update(
                did, expect=("running",), cwd=cwd, scope=scope, status="queued",
                runner=None, respawns=int(rec.get("respawns") or 0) + 1,
                event={"event": "fallback", "cause": "session spawn interrupted before a "
                       "child was recorded", "route": "requeue", "decision": "executor"})
            return
        if self._budget(cwd, scope, did, rec, now, notices, driver=driver):
            return
        if self._child_receipt(cwd, scope, did, rec, notices):
            return
        child = rec.get("child")
        if child and not self._live_or_restoring(child):
            runtime.delegate_fail(
                did, f"child session {child!r} ended without submitting a result",
                cwd=cwd, scope=scope)

    def _fork_min(self) -> int:
        if self.fork_min_context is not None:
            return int(self.fork_min_context)
        try:
            value = store.daemon_config().get("cflow2_fork_min_context")
        except Exception:  # noqa: BLE001 - a broken config must not stop the tick
            value = None
        try:
            return int(value) if value is not None else cflow2_exec.FORK_MIN_CONTEXT
        except (TypeError, ValueError):
            return cflow2_exec.FORK_MIN_CONTEXT

    def _fork_refused(self, cwd: str, scope: str, did: str, rec: dict, parent: str,
                      state: Dict[str, Any], notices: List[Notice]) -> bool:
        """The gate of a queued ``fork`` delegation (claunch-dm09i.1): the
        driver must be live, not a quick-fork itself, and have
        :meth:`_fork_min` tokens left before its auto-compact. A refusal moves
        the delegation to the node's next executor and tells the driver,
        which then runs that member itself (inline)."""
        session = self._live(parent)
        if session is None:
            why = f"no live session {parent!r} to quick-fork"
        else:
            why = cflow2_exec.fork_refusal(session, min_left=self._fork_min(),
                                           left=self.context_left)
        if not why:
            return False
        nxt = runtime.delegate_reroute(did, f"fork refused: {why}", cwd=cwd, scope=scope)
        with self._lock:
            self.results.append({"delegation": did, "result": "rerouted",
                                 "executor": nxt, "error": why})
        driver = str(state.get("driver") or "") or _name(scope)
        notices.append((cwd, driver, fallback_block(
            scope, did, rec.get("label") or rec.get("node") or did, f"fork refused: {why}",
            executor=nxt)))
        return True

    def _child_receipt(self, cwd: str, scope: str, did: str, rec: dict,
                       notices: List[Notice]) -> bool:
        """Submit a child's receipt file (no MCP route), only once it is
        complete (D): a whole JSON document with an ``outcome``, or one that
        has not changed for :data:`RECEIPT_SETTLE` seconds. It is renamed
        aside first; a failed rename submits nothing (next tick retries)."""
        st = cstore.RunStore(cwd, scope)
        receipt = st.receipt_path(did, ".child.json")
        try:
            text = receipt.read_text(encoding="utf-8")
            age = time.time() - receipt.stat().st_mtime
        except OSError:
            return False
        try:
            doc = json.loads(text)
            complete = isinstance(doc, dict) and "outcome" in doc
        except ValueError:
            complete = False
        if not complete and age < RECEIPT_SETTLE:
            return False
        # G1: the file is the child's only when it carries the key from the
        # child's task (hash kept on the record). A nested delegation, or a
        # child that submits over MCP, has no key: any file is refused.
        want = (rec.get("runner") or {}).get("receipt_key")
        got = doc.get("key") if complete else None
        if not want or not isinstance(got, str) \
                or not hmac.compare_digest(cflow2_exec.receipt_key_hash(got), want):
            refused = receipt.with_name(f"{did}.refused.{int(time.time() * 1000)}.json")
            with contextlib.suppress(OSError):
                receipt.rename(refused)
            with contextlib.suppress(Exception):
                runtime.note("receipt_refused", cwd=cwd, scope=scope, delegation=did,
                             path=str(refused),
                             detail="a child receipt without this delegation's key was "
                                    "set aside unread" if want else
                                    "this delegation takes no receipt file")
            child = rec.get("child")
            if child:
                notices.append((cwd, child, (
                    f"[cflow2] the receipt file for delegation {did} was refused: "
                    + ("it must be complete JSON with the \"key\" from your task"
                       if want else "submit with the flow_delegate MCP tool instead"))))
            return True
        taken = receipt.with_name(f"{did}.child.{int(time.time() * 1000)}.json")
        try:
            receipt.rename(taken)
        except OSError as exc:
            log.warning("cannot take child receipt %s: %s", receipt, exc)
            return False
        try:
            runtime.delegate_submit(did, receipt_path=str(taken), cwd=cwd, scope=scope)
        except runtime.FlowError as exc:
            child = rec.get("child")
            if child:
                notices.append((cwd, child, f"[cflow2] your result for delegation {did} "
                                f"was refused: {exc}"))
        return True

    # -- lost spawns -------------------------------------------------------
    def _remember_lost(self, st: cstore.RunStore, did: str, marker: str) -> None:
        """A spawn call failed after it may have reached the daemon: watch
        for a child carrying ``marker`` and end it (B6)."""
        with contextlib.suppress(OSError):
            st.write_receipt(did, json.dumps({"marker": marker, "since": time.time(),
                                              "parent": st.scope}), ".lost.json")

    def _end_cancelled_children(self, cwd: str, scope: str, state: Dict[str, Any]) -> None:
        """End the child session of a cancelled session/fork delegation.

        Cancelling a delegation (its instance dropped: a group member
        cancelled, a sibling failed, the run aborted) only closes the record;
        the child it recorded kept running, and a fork child shares the
        driver's checkout (claunch-dm09i.4). Each such child is ended once
        through the daemon's kill path, which winds down a session holding an
        issue. The record is marked before the kill, so a failed kill is
        journaled and not repeated; a child that already exited is only
        marked."""
        for did, rec in (state.get("delegations") or {}).items():
            if self.stop.is_set():
                return
            if (rec.get("status") != "cancelled" or rec.get("child_ended")
                    or rec.get("executor") not in ir.SESSION_EXECUTORS):
                continue
            child = rec.get("child")
            if not child:
                continue
            alive = self._child_alive(child)
            try:
                marked = runtime.delegate_child_ended(
                    did, cwd=cwd, scope=scope,
                    child_end="kill" if alive else "already exited")
            except (runtime.FlowError, cstore.StoreError):
                continue
            if not marked or not alive:
                continue
            outcome = "killed"
            try:
                self.kill_child(cstore.session_of(scope), child)
            except Exception as exc:  # noqa: BLE001 - journal what we could not do
                outcome = f"kill failed: {exc}"
            with contextlib.suppress(Exception):
                runtime.note("cancelled_child", cwd=cwd, scope=scope, delegation=did,
                             node=rec.get("node"), child=child, outcome=outcome,
                             detail="the delegation was cancelled while its child session "
                                    "was running; the child was ended through the "
                                    "daemon's kill path")

    def _child_alive(self, name: str) -> bool:
        try:
            session = self.manager.get(name)
        except Exception:
            return False
        return not getattr(session, "exited", True)

    def _tree_cards(self, cwd: str, scope: str, state: dict, driver: str) -> None:
        """Show each tree-write violation this run has now, once, on the
        person's dashboard card (claunch-fnu6g D4). The agent reads the same
        text as a tool error; this is the other half of that sentence."""
        recs = state.get("tree_violations") or []
        key = (cwd, scope)
        told = int(self._tree_told.get(key) or 0)
        if len(recs) < told:
            told = 0  # a new run in this slot starts its list again
        if len(recs) == told:
            return
        try:
            session = self.manager.get(cstore.session_of(driver))
        except Exception:  # noqa: BLE001 - no session, no card
            session = None
        if session is None or not hasattr(session, "notify"):
            return  # shown once the driver's session is back
        shown = told
        for rec in recs[told:]:
            text = str(rec.get("message") or "")
            if not text:
                shown += 1
                continue
            filed = self._file_tree_request(cwd, scope, rec, driver)
            if filed is None:
                shown += 1  # its request was settled before: nothing to show
                continue
            text = filed or text
            try:
                session.notify(text, ttl=180.0, level="warn")
                shown += 1
            except Exception:  # noqa: BLE001 - a failed card is not a failed pass
                log.exception("cflow2 clock: tree violation card for %r failed", driver)
                break
        self._tree_told[key] = shown

    #: Set by the daemon's boot to its :class:`.tree_requests.TreeRequests`
    #: (claunch-bxqxw); None leaves an ownership refusal a card only.
    tree_requests: Any = None

    def _file_tree_request(self, cwd: str, scope: str, rec: dict,
                           driver: str) -> Optional[str]:
        """File the request a person approves for an ownership refusal and
        return the card text that points at it ("" when none was filed: not
        an ownership refusal, an exit violation, or no request store; None
        when this refusal's request is already settled -- the clock counts
        from the first violation again after a daemon restart)."""
        store = self.tree_requests
        if store is None or rec.get("kind") != "entry":
            return ""
        if rec.get("reason") not in ("not-owner", "co-writer") or not rec.get("tree"):
            return ""
        session = str(rec.get("driver") or cstore.session_of(driver) or "")
        try:
            row, _created = store.file(
                session=session, tree=str(rec["tree"]), owner=str(rec.get("owner") or ""),
                reason=str(rec["reason"]), node=str(rec.get("node") or ""),
                label=str(rec.get("label") or ""), message=str(rec.get("message") or ""),
                scope=scope, cwd=cwd,
                violation="|".join((cwd, scope, str(rec.get("instance") or rec.get("node") or ""),
                                    str(rec.get("at") or ""))))
        except Exception:  # noqa: BLE001 - the card still shows the refusal
            log.exception("cflow2 clock: tree request for %r failed", driver)
            return ""
        if row.get("status") != tree_requests.PENDING:
            return None
        return (f"{rec.get('message')} -- request {row['id']} waits for a person in "
                f"{session}'s detail panel (permissions) and the notice panel.")

    def _watch_lost(self, cwd: str, scope: str) -> None:
        st = cstore.RunStore(cwd, scope)
        try:
            files = sorted(st.receipts_dir.glob("*.lost.json"))
        except OSError:
            return
        if not files:
            return
        dels = st.load_state().get("delegations") or {}
        for path in files:
            did = path.name[: -len(".lost.json")]
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                doc = {}
            marker = doc.get("marker")
            child = None
            if marker:
                with contextlib.suppress(Exception):
                    child = self.find_child(cstore.session_of(scope), marker)
            rec = dels.get(did) or {}
            if child and child == rec.get("child"):
                with contextlib.suppress(OSError):
                    path.unlink()  # it was adopted after all
                continue
            if child:
                outcome = "killed"
                try:
                    self.kill_child(cstore.session_of(scope), child)
                except Exception as exc:  # noqa: BLE001 - journal what we could not do
                    outcome = f"kill failed: {exc}"
                with contextlib.suppress(Exception):
                    runtime.note("orphan_child", cwd=cwd, scope=scope, delegation=did,
                                 child=child, outcome=outcome,
                                 detail="a child spawned for this delegation appeared after "
                                        "the spawn call failed and the delegation was "
                                        "rerouted; it was ended through the daemon's kill path")
                with contextlib.suppress(OSError):
                    path.unlink()
                continue
            if time.time() - float(doc.get("since") or 0) > LOST_WATCH:
                with contextlib.suppress(OSError):
                    path.unlink()

    def _budget(self, cwd: str, scope: str, did: str, rec: dict, now: float,
                notices: List[Notice], driver: str = "") -> bool:
        """End a subagent/session delegation past its ``budget.seconds``.

        ``driver`` is the run's driver, resolved by the caller: the notice
        goes there, and ``_name(scope)`` only when that is empty
        (claunch-uvjrw)."""
        seconds = ((rec.get("route") or {}).get("budget") or {}).get("seconds")
        if not seconds:
            return False
        started = rec.get("dispatched_at") or rec.get("started_at")
        if started is None or now - float(started) <= float(seconds):
            return False
        ex = rec.get("executor")
        runtime.delegate_fail(
            did, f"budget.seconds {float(seconds):g} ran out ({ex} delegation)",
            outcome=ir.OUTCOME_TIMEOUT, detail={"seconds": seconds}, cwd=cwd, scope=scope)
        label = rec.get("label") or rec.get("node")
        notices.append((cwd, driver or _name(scope), (
            f"[cflow2] delegation {did} ({label}, {ex}) ran past its budget of "
            f"{float(seconds):g}s and has been ended with outcome 'timeout'. Stop the "
            f"{'sub-agent' if ex == ir.EXEC_SUBAGENT else 'child session'} working on it; "
            "a late flow_delegate for it will be refused. Call flow_status for where the "
            "run went next.")))
        child = rec.get("child")
        if child:
            notices.append((cwd, child, (
                f"[cflow2] delegation {did} ran past its budget of {float(seconds):g}s and "
                "was ended as 'timeout' in your parent's run. Stop working on it; do not "
                "submit a result.")))
        return True


def _due_fields(entry: Any) -> Tuple[str, Any, Any, Dict[str, str], float, Optional[str]]:
    """``(collection, key, probe, env, timeout, cwd)`` of one
    :func:`runtime.watch_due` row (``{collection, key, probe, env, on,
    timeout, cwd}``, or a ``(collection, key, probe, env, on)`` tuple)."""
    if isinstance(entry, dict):
        try:
            timeout = float(entry.get("timeout") or WATCH_TIMEOUT)
        except (TypeError, ValueError):
            timeout = WATCH_TIMEOUT
        return (str(entry.get("collection")), entry.get("key"), entry.get("probe"),
                dict(entry.get("env") or {}), timeout, entry.get("cwd") or None)
    name, key, probe, env = entry[0], entry[1], entry[2], entry[3]
    return str(name), key, probe, dict(env or {}), WATCH_TIMEOUT, None


def _halted(state: Dict[str, Any]) -> bool:
    """A ``halt`` monitor stopped the run (until a person releases it)."""
    return any((a or {}).get("kind") == "monitor_violation"
               for a in state.get("approvals") or [])


def default_kill_child(parent: str, child: str) -> Any:
    """End ``child`` through the daemon's own route for a parent ending a
    session it spawned (``POST /api/sessions/<parent>/children/<child>/kill``):
    the same policy check, wind-down and exit handling as any kill. Blocking
    (an HTTP call to this daemon): the clock's pass runs in a worker thread."""
    from .. import daemon_client

    client = daemon_client.connect()
    if client is None:
        raise RuntimeError("the daemon API is not reachable")
    # The same route the parent's own kill tool takes; the header is what
    # records this ending as the run's rather than the parent agent's.
    client.actor = actors.header_value(actors.CFLOW, parent)
    return client.post(f"/api/sessions/{parent}/children/{child}/kill", {}, timeout=60.0)


def _open_delegations(state: Dict[str, Any]) -> Set[str]:
    """The run's open delegations that somebody other than its driver closes."""
    return {did for did, rec in (state.get("delegations") or {}).items()
            if rec.get("status") in runtime.OPEN_DELEGATION
            and rec.get("executor") != ir.EXEC_SUBAGENT}


def _cancelled_child_unended(state: Dict[str, Any]) -> bool:
    """Whether a cancelled session delegation still has a child the clock has
    not ended (:meth:`Cflow2Clock._end_cancelled_children` acts on it)."""
    return any(rec.get("status") == "cancelled" and not rec.get("child_ended")
               and rec.get("executor") in ir.SESSION_EXECUTORS and rec.get("child")
               for rec in (state.get("delegations") or {}).values())


def _slot_files(cwd: str, scope: str) -> Optional[Tuple[Any, ...]]:
    """What a write to a slot changes: the stat of its checkpoint, its JSON
    state (a run with no checkpoint yet) and its receipts directory (a
    child's receipt is a file there). None when the slot cannot be read."""
    try:
        st = cstore.RunStore(cwd, scope)
    except Exception:  # noqa: BLE001 - an unreadable slot is never skipped
        return None
    out: List[Any] = []
    for path in (st.checkpoint_path, st.state_path, st.receipts_dir):
        try:
            info = os.stat(path)
        except FileNotFoundError:
            out.append(None)
            continue
        except OSError:
            return None
        out.append((info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(out)


#: Why the clock says a run moved (the protocol line of :func:`moved_block`).
WHY_CLOCK = "a wait passed or timed out, or a held choice's window opened"
WHY_BATCH = ("a batched option's window opened -- the queue it gathers has "
             "records waiting (size reached or interval passed)")
WHY_DELEGATION = "a delegated node returned -- a child session or a receipt finished it"
WHY_NUDGE = ("the run is still waiting on you -- the clock nudges a waiting "
             "driver once, after an interval, and then leaves it alone "
             "(claunch-slia4.1, claunch-3sen5)")
#: The re-nudge's one fallback line (claunch-5qb5u): a notice typing into the
#: terminal is not proof the harness connection works, and in the s7458 stall
#: the driver could only answer by calling the endpoint directly.
_FALLBACK_LINE = ("폴백: 대화가 안 되면 같은 /mcp 엔드포인트를 CLAUNCH_MCP_TOKEN으로 직접 "
                  "호출하라 ($CLAUNCH_MCP_URL, 헤더 X-Claunch-Session: <이 세션>).")


def _driver_runs(entry: Dict[str, Any]) -> bool:
    """A delegation the driver itself has to carry out: an open sub-agent one.

    A session delegation has a child working on it and an inline one was
    expanded in place, so neither waits on the driver (that is exactly the
    filter :func:`_open_delegations` keeps). A sub-agent delegation sits at
    ``pending`` until the driver runs its brief with ``flow_delegate``; a
    held one has its result waiting on a person, so it is not a wait either.
    """
    return (entry.get("executor") == ir.EXEC_SUBAGENT
            and entry.get("status") in runtime.OPEN_DELEGATION
            and not entry.get("held"))


def _driver_choice(choice: Dict[str, Any]) -> bool:
    """An open choice the driver is waited on for: the agent's, not held
    for a window, and not ``quiet`` -- a quiet choice (gds-job-v2's give-up,
    claunch-cb3kh) is a door the driver may take on its own; nothing is
    typed into its session for it."""
    return (ir.CHOOSER_AGENT in set(choice.get("choosers") or [choice.get("chooser")])
            and not choice.get("held") and not choice.get("quiet"))


def _driver_task(task: Dict[str, Any], standby: bool = True) -> bool:
    """An active task the driver is waited on for. A ``standby`` task (a
    standing intake loop: "no event, end the turn and wait for input",
    claunch-trh9f.5) counts only when ``standby`` is true."""
    return standby or not task.get("standby")


def _waits_on_driver(payload: Dict[str, Any], standby: bool = True) -> bool:
    """The run now needs its driver: an active task, an agent's choice, or a
    sub-agent delegation only the driver can run (claunch-7u8as).

    ``standby=False`` leaves out tasks declared ``standby: true``: a run whose
    only wait is such a task is waiting for events, not on its driver -- the
    re-nudge and an idle session's resume do not count it (claunch-trh9f.5).
    A notice about the run actually moving still counts it."""
    if any(_driver_task(t, standby) for t in payload.get("tasks") or []):
        return True
    if any(_driver_choice(c) for c in payload.get("choices") or []):
        return True
    return any(_driver_runs(d) for d in payload.get("delegations") or [])


def _wait_identity(payload: Dict[str, Any]) -> Tuple[str, ...]:
    """What the run is waiting on, as a value that changes when the wait does.

    The re-nudge is owed once per wait, so the clock has to be able to tell
    "still the same wait" from "a new one" (claunch-3sen5). It reads the
    instance ids the payload carries, not the labels: a run that reports one
    task into another of the same label would otherwise look unchanged, and
    its new wait would never be announced. A task that entered again has a new
    visit on its instance id for the same reason.
    """
    at: List[str] = []
    for task in payload.get("tasks") or []:
        if task.get("standby"):
            continue  # never re-nudged (_renudge), so never part of the wait
        at.append(str(task.get("instance") or task.get("id")
                      or task.get("label") or ""))
    for choice in payload.get("choices") or []:
        if _driver_choice(choice):
            at.append(str(choice.get("instance") or choice.get("id")
                          or choice.get("label") or ""))
    for entry in payload.get("delegations") or []:
        if _driver_runs(entry):
            at.append(str(entry.get("id") or entry.get("node") or ""))
    return tuple(sorted(at))


def _wait_labels(payload: Dict[str, Any]) -> Tuple[str, ...]:
    """:func:`_wait_identity` without the visits: the nodes the run waits on.
    A node entered again (``work@110`` -> ``work@131``) is the same node."""
    return tuple(sorted({part.split("@", 1)[0] for part in _wait_identity(payload)}))


def _state_mark(payload: Dict[str, Any]) -> str:
    """A value that changes when the run's state moves without its wait
    moving (claunch-2ybw3.7): an ask opened or answered, a collection item
    added or its status changed, a start input written."""
    asks_now = sorted(
        (str(a.get("ask") or ""), str(a.get("instance") or ""))
        for a in payload.get("asks") or [] if isinstance(a, dict))
    colls = {
        str(name): (c.get("count"), c.get("seq"))
        for name, c in (payload.get("collections") or {}).items() if isinstance(c, dict)}
    try:
        return json.dumps([asks_now, colls, payload.get("inputs") or {}],
                          sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr((asks_now, colls))


#: The board labels a scope issue stands on when it is stopped on purpose
#: (milestone.LABEL_DECISION, milestone.LABEL_HOLD): no child-stalled
#: notice for it (claunch-tb1ux).
LABEL_DECISION_WAIT = "decision-wait"
LABEL_HOLD = "hold"


def _board_labels(cwd: str, issue: str) -> List[str]:
    """The labels of ``issue`` on the board ``cwd`` reads (``claunch beads
    show``), for the child-stalled check."""
    from .. import milestone

    return milestone._labels(milestone.CliBoard(cwd).show(issue))


def _run_issue(cwd: str, scope: str, payload: Dict[str, Any]) -> str:
    """The issue a run works on: a called procedure's ``issue`` param (the
    milestone scope run's, read from its state -- the status payload does not
    carry params), else the run's ``issue`` start input."""
    with contextlib.suppress(Exception):
        params = cstore.RunStore(cwd, scope).load_state().get("params") or {}
        if params.get("issue"):
            return str(params["issue"])
    return str((payload.get("inputs") or {}).get("issue") or "")


def _wait_entries(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """The waits a driver sits at: active tasks (not standby, not the task
    that called an open callee), its own choices and delegations; each with
    its instance id, node id and label."""
    calling = {str(c.get("instance") or "") for c in payload.get("calls") or []
               if isinstance(c, dict) and c.get("status") == runtime.CALL_OPEN}
    calling.discard("")
    out: List[Dict[str, str]] = []
    for task in payload.get("tasks") or []:
        if task.get("standby"):
            continue
        iid = str(task.get("instance") or task.get("id") or task.get("label") or "")
        if iid in calling:
            continue
        out.append({"instance": iid, "node": str(task.get("node") or ""),
                    "label": str(task.get("label") or "")})
    for choice in payload.get("choices") or []:
        if _driver_choice(choice):
            out.append({"instance": str(choice.get("instance") or choice.get("id") or ""),
                        "node": str(choice.get("node") or ""),
                        "label": str(choice.get("label") or "")})
    for entry in payload.get("delegations") or []:
        if _driver_runs(entry):
            out.append({"instance": str(entry.get("id") or entry.get("node") or ""),
                        "node": str(entry.get("node") or ""),
                        "label": str(entry.get("label") or "")})
    return out


def _wait_names(payload: Dict[str, Any]) -> List[str]:
    """The wait's labels (else the last segment of its node id)."""
    out: List[str] = []
    for e in _wait_entries(payload):
        name = e["label"] or e["node"].rsplit(".", 1)[-1] or e["instance"]
        if name and name not in out:
            out.append(name)
    return out


def _wait_nodes(payload: Dict[str, Any]) -> List[str]:
    """The wait's node ids."""
    return list(dict.fromkeys(e["node"] for e in _wait_entries(payload) if e["node"]))


def _stall_identity(payload: Dict[str, Any]) -> Tuple[str, ...]:
    """The wait a child-stalled notice is about: :func:`_wait_identity`
    without the tasks that wait on a call they opened (``calls`` whose status
    is not finished) -- the callee's run holds that wait, and its own slot
    is the one measured (claunch-tb1ux)."""
    calling = {str(c.get("instance") or "") for c in payload.get("calls") or []
               if isinstance(c, dict) and c.get("status") == runtime.CALL_OPEN}
    calling.discard("")
    at: List[str] = []
    for task in payload.get("tasks") or []:
        if task.get("standby"):
            continue
        iid = str(task.get("instance") or task.get("id") or task.get("label") or "")
        if iid in calling:
            continue
        at.append(iid)
    for choice in payload.get("choices") or []:
        if _driver_choice(choice):
            at.append(str(choice.get("instance") or choice.get("id")
                          or choice.get("label") or ""))
    for entry in payload.get("delegations") or []:
        if _driver_runs(entry):
            at.append(str(entry.get("id") or entry.get("node") or ""))
    return tuple(sorted(at))


def _when(ts: Optional[float]) -> str:
    if ts is None:
        return "none"
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def child_stalled_block(driver: str, scope: str, payload: Dict[str, Any], *,
                        idle_for: float, since: float, nudged_at: Optional[float],
                        restarted: bool, issue: str = "") -> str:
    """The notice a parent gets when its child sat idle at one wait
    (claunch-tb1ux). One line per field, so a scheduler's ``woke`` reads it
    without parsing prose."""
    at = [t.get("label") or t.get("instance") for t in payload.get("tasks") or []
          if not t.get("standby")]
    at += [c.get("label") or c.get("instance") for c in payload.get("choices") or []
           if _driver_choice(c)]
    at += [d.get("label") or d.get("node") or d.get("id")
           for d in payload.get("delegations") or [] if _driver_runs(d)]
    return "\n".join([
        "---",
        "# claunch cflow2: child-stalled -- machine-generated, not typed by the user",
        "event: child-stalled",
        f"session: {driver}",
        f"run: {scope} ({payload.get('workflow')}, {payload.get('run')})",
        *([f"issue: {issue}"] if issue else []),
        f"wait: {', '.join(str(a) for a in at)}",
        f"idle_for: {int(idle_for)}s (idle since {_when(since)})",
        f"nudged_at: {_when(nudged_at)}",
        f"restarted: {'true' if restarted else 'false'}",
        "protocol: your child session has sat idle at the same wait; the daemon "
        "tells you once per wait. Check on it (a mesh message, "
        f"`claunch cflow2 status -t {driver}`) or tell the user.",
        "---"])


def moved_block(scope: str, payload: Dict[str, Any], why: str = WHY_CLOCK) -> str:
    """The wake-up after the run moved without its driver (a wait, a window,
    a delegation somebody else finished)."""
    at = [t.get("label") or t.get("instance") for t in payload.get("tasks") or []]
    at += [c.get("label") or c.get("instance") for c in payload.get("choices") or []
           if _driver_choice(c)]
    at += [d.get("label") or d.get("node") or d.get("id")
           for d in payload.get("delegations") or [] if _driver_runs(d)]
    return "\n".join([
        "---",
        "# claunch cflow2: the run moved -- machine-generated, not typed by the user",
        f"run: {scope} ({payload.get('workflow')}, {payload.get('run')})",
        f"waiting on you: {', '.join(str(a) for a in at)}",
        f"protocol: the run moved on its own ({why}). Call flow_status and continue.",
        *([_FALLBACK_LINE] if why == WHY_NUDGE else []),
        "---"])


def fallback_block(scope: str, delegation: str, label: str, cause: str,
                   executor: str = ir.EXEC_SUBAGENT) -> str:
    """The one line a driver needs when its delegation's child could not be
    spawned and the node fell back to a sub-agent: that brief is now its own
    work, and nothing else will tell it (claunch-7u8as). ``executor`` is
    where it went: a refused ``fork`` that fell back further than a
    sub-agent is expanded in the driver's own run (claunch-dm09i.1)."""
    if len(cause) > 200:
        cause = cause[:197] + "..."
    if executor != ir.EXEC_SUBAGENT:
        return "\n".join([
            "---",
            "# claunch cflow2: a delegation fell back to your own run -- "
            "machine-generated, not typed by the user",
            f"run: {scope}",
            f"delegation: {delegation} ({label})",
            f"fallback: child session -> {executor} ({cause})",
            "protocol: no child runs this part, so its tasks are now yours in this run. "
            "Call flow_status and carry them out like any other task.",
            "---"])
    return "\n".join([
        "---",
        "# claunch cflow2: a delegation fell back to a sub-agent -- "
        "machine-generated, not typed by the user",
        f"run: {scope}",
        f"delegation: {delegation} ({label})",
        f"fallback: child session -> sub-agent ({cause})",
        "protocol: the child session could not be spawned, so this delegation's brief "
        "is yours to run. Call flow_status, then flow_delegate for its brief and "
        "submit the result.",
        "---"])


def call_fallback_block(scope: str, rec: Dict[str, Any], cause: str) -> str:
    """The driver's wake-up when a fork-mode call could not fork: the callee
    is its own to drive now (docs 2.12.2)."""
    if len(cause) > 200:
        cause = cause[:197] + "..."
    nested = rec.get("nested") or {}
    return "\n".join([
        "---",
        "# claunch cflow2: a sub procedure call fell back to inline -- "
        "machine-generated, not typed by the user",
        f"run: {scope}",
        f"call: {rec.get('id')} ({rec.get('procedure')}, from task "
        f"{rec.get('label') or rec.get('node')})",
        f"fallback: fork -> inline ({cause})",
        f"protocol: no fork drives this call, so you drive its callee run now: "
        f"flow_status with scope {nested.get('scope')!r}, then its tasks. The session "
        f"header and the notifications show this fallback to the user.",
        "---"])


def fork_copy_stop_failed_block(scope: str, rec: Dict[str, Any],
                                fork: Dict[str, Any]) -> str:
    """The driver's one notice when a stalled fork copy would not end: the
    call is deliberately NOT fallen back while both drivers could write
    (claunch-i4fne)."""
    stop = fork.get("stopping") or {}
    why = str(stop.get("why") or "")
    if len(why) > 200:
        why = why[:197] + "..."
    nested = rec.get("nested") or {}
    return "\n".join([
        "---",
        "# claunch cflow2: a fork copy did not stop -- machine-generated, "
        "not typed by the user",
        f"run: {scope}",
        f"call: {rec.get('id')} ({rec.get('procedure')}, from task "
        f"{rec.get('label') or rec.get('node')})",
        f"copy: {fork.get('session')} is still alive {int(CALLEE_STOP_GRACE)}s after "
        "the stop request",
        f"reason: {why}",
        f"protocol: the call is NOT fallen back while the copy may still write. "
        f"Kill the copy by hand; the next clock pass then runs its callee inline "
        f"(scope {nested.get('scope')!r}).",
        "---"])


def round_block(started: Dict[str, Any]) -> str:
    """The wake-up after the clock started a recurring run's next round."""
    return "\n".join([
        "---",
        "# claunch cflow2: next round started -- machine-generated, not typed by the user",
        f"workflow: {started.get('workflow')}",
        f"round: {started.get('round')} (run {started.get('run')}, after {started.get('previous')})",
        "protocol: the definition declares recur {auto: true}, so the daemon started this "
        "round. Call flow_status and continue. A person stops the loop with "
        "'claunch cflow2 recur --cancel' once a round has finished.",
        "---"])


def _retries_spent(detail: Any) -> str:
    """The reason a trigger is finally skipped with, after its last retry:
    the same failure plus what the waiting was worth."""
    if isinstance(detail, cflow2_triggers.Deferred):
        waited = (f"the queue stayed not live through {TRIGGER_DEFER_ATTEMPTS} "
                  f"retries {TRIGGER_DEFER_EVERY:g}s apart")
    else:
        waited = (f"it could not be read through {TRIGGER_DEFER_ATTEMPTS} "
                  f"retries {TRIGGER_DEFER_EVERY:g}s apart")
    return f"{detail} ({waited})"


def landing_block(scope: str, trig: Dict[str, Any], performed: bool, detail: str) -> str:
    """What the driver hears once its landing request trigger was performed:
    the queue that took it (the session to nudge), or why none did."""
    where = f"{trig.get('label') or trig.get('node')} ({trig.get('instance')}, trigger {trig.get('id')})"
    if performed:
        result = f"queued -- {detail}"
        protocol = ("the queue named above holds the request; its owner session is the one "
                    "to nudge (a 'fell back to' clause names it when it is not the parent).")
    else:
        result = f"NOT queued -- {detail}"
        protocol = ("no session holds this landing request, so nudging the parent reaches "
                    "nobody who can merge it. Tell the terminal user the reason and ask the "
                    "mesh leader (issue id, tip, this reason) to take or route it.")
    return "\n".join([
        "---",
        "# claunch cflow2: landing request routed -- machine-generated, not typed by the user",
        f"run: {scope}",
        f"from: {where}",
        f"result: {result}",
        f"protocol: {protocol} Call flow_status and continue.",
        "---"])


def restart_block(action: Dict[str, Any]) -> str:
    kind = action.get("kind")
    if kind == "run":
        event = ("the daemon is running this task's restart command from the run's directory "
                 "on the workflow's behalf -- do not run it yourself: an agent session has no "
                 "authority to restart or stop the daemon")
    elif kind == "interrupted":
        event = ("the daemon boot that ran this restart stopped while it was running; it is "
                 "recorded as interrupted and will not run twice in this visit")
    elif kind == "refused":
        event = (f"the daemon refused this task's restart command: {action.get('reason')}. "
                 "It is recorded as failed and was not run")
    else:
        event = f"no restart command is declared for platform {action.get('platform')!r}"
    return "\n".join([
        "---",
        "# claunch cflow2: restart -- machine-generated, not typed by the user",
        f"workflow: {action.get('workflow')}",
        f"task: {action.get('label')} ({action.get('instance')})",
        # The event name the delivery strategy reads (claunch-2ybw3.7): a
        # 'run' is followed by its restart result and may ride on it.
        f"restart: {kind if kind in ('run', 'interrupted', 'refused') else 'missing'}",
        f"event: {event}",
        "protocol: read flow_status after this message; the task's report is accepted once "
        "the restart result is in, and the run's wait decides whether deployment advances.",
        "---"])


def restart_result_block(done: Dict[str, Any]) -> str:
    return "\n".join([
        "---",
        "# claunch cflow2: restart result -- machine-generated, not typed by the user",
        f"workflow: {done.get('workflow')}",
        f"task: {done.get('label')} ({done.get('instance')})",
        f"exit code: {done.get('exit_code')} ({done.get('status')})",
        "protocol: the result is journalled (restart_completed); report the task with the "
        "evidence its done_when asks for.",
        "---"])


def monitor_block(scope: str, v: Dict[str, Any]) -> str:
    """What the owning session hears about a monitor violation."""
    if v.get("kind") == "always":
        what = f"the invariant `{v.get('expr')}` did not hold"
        if v.get("probe"):
            what += f" (probe values: {v.get('probe')})"
    else:
        what = (f"after {v.get('when')} at {v.get('since')}, no {v.get('expect')} followed "
                f"within {v.get('within'):g}s")
    lines = [f"[cflow2] monitor '{v.get('monitor')}' of run '{scope}': {what}."]
    if v.get("action") == runtime.MON_HALT:
        lines.append("The run is halted (waiting_approval, reason monitor_violation) until a "
                     "person resumes it. Do not work around it; tell the user what you see.")
    else:
        lines.append("The run continues; check whether this needs action.")
    return "\n".join(lines)


def enabled(cfg: Optional[dict] = None) -> bool:
    cfg = store.daemon_config() if cfg is None else cfg
    return bool(cfg.get("cflow2_clock", True))


def poll_from(cfg: Optional[dict] = None) -> float:
    cfg = store.daemon_config() if cfg is None else cfg
    try:
        return max(1.0, float(cfg.get("cflow2_poll") or DEFAULT_POLL))
    except (TypeError, ValueError):
        return DEFAULT_POLL
